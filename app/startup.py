"""Installer-only, per-user elevated launch tasks. No restart/watchdog behavior."""

import logging
import os
from pathlib import Path
import sys
import time


TASK_PREFIX = 'Conduit-Logon-'
NETWORK_WATCHER_PREFIX = TASK_PREFIX + 'Network-'
# Retained strictly so mode switches and uninstall clean up tasks created by <= 7.3.5.
LEGACY_WIFI_PREFIX = TASK_PREFIX + 'WiFi-'
CONDUIT_RUNNING_MUTEX = 'Local\\ConduitAppRunning'
CONDUIT_WATCHER_MUTEX = 'Local\\ConduitNetworkWatcher'
CONDUIT_SHOW_EVENT = 'Local\\ConduitShowWindow'
_MUTEX_SYNCHRONIZE = 0x00100000
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183


def configure_startup_task(task, executable, user_sid, *, auto_start=True):
    task.RegistrationInfo.Description = 'Launch Conduit with approved administrator privileges.'
    task.Principal.UserId = user_sid
    task.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    task.Principal.RunLevel = 1  # TASK_RUNLEVEL_HIGHEST
    task.Settings.ExecutionTimeLimit = 'PT0S'
    task.Settings.DisallowStartIfOnBatteries = False
    task.Settings.StopIfGoingOnBatteries = False
    task.Settings.MultipleInstances = 2  # TASK_INSTANCES_IGNORE_NEW
    if auto_start:
        trigger = task.Triggers.Create(9)  # TASK_TRIGGER_LOGON
        trigger.UserId = user_sid
    action = task.Actions.Create(0)  # TASK_ACTION_EXEC
    action.Path = executable
    action.Arguments = ''
    action.WorkingDirectory = str(Path(executable).parent)


def configure_network_watcher_task(task, executable, user_sid):
    configure_startup_task(task, executable, user_sid, auto_start=True)
    task.RegistrationInfo.Description = (
        'Listen passively for verified Conduit configured-network peers and launch Conduit.'
    )
    task.Actions.Item(1).Arguments = '--conduit-network-watcher'


def task_is_owned(task, executable, arguments=''):
    actions = task.Definition.Actions
    if actions.Count != 1:
        return False
    action = actions.Item(1)
    return (
        action.Type == 0
        and os.path.normcase(action.Path) == os.path.normcase(executable)
        and (action.Arguments or '') == arguments
    )


def _running_mutex_api():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return ctypes, kernel32


def acquire_running_marker():
    """Hold a session-scoped named mutex while Conduit is open."""
    if os.name != 'nt':
        return None
    try:
        _ctypes, kernel32 = _running_mutex_api()
        return kernel32.CreateMutexW(None, False, CONDUIT_RUNNING_MUTEX) or None
    except Exception:
        return None


def release_running_marker(handle):
    if not handle or os.name != 'nt':
        return
    try:
        _ctypes, kernel32 = _running_mutex_api()
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def is_conduit_running():
    """Return True if a Conduit GUI instance currently holds the session mutex."""
    if os.name != 'nt':
        return False
    try:
        ctypes, kernel32 = _running_mutex_api()
        ctypes.set_last_error(0)
        handle = kernel32.OpenMutexW(_MUTEX_SYNCHRONIZE, False, CONDUIT_RUNNING_MUTEX)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    except Exception:
        return False


def acquire_watcher_marker():
    """Hold a single-instance mutex for the headless configured-network watcher."""
    if os.name != 'nt':
        return None, False
    try:
        ctypes, kernel32 = _running_mutex_api()
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, CONDUIT_WATCHER_MUTEX)
        if not handle:
            return None, ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        already_exists = ctypes.get_last_error() == _ERROR_ALREADY_EXISTS
        return handle, already_exists
    except Exception:
        return None, False


def release_watcher_marker(handle):
    release_running_marker(handle)


def is_watcher_running():
    if os.name != 'nt':
        return False
    try:
        ctypes, kernel32 = _running_mutex_api()
        ctypes.set_last_error(0)
        handle = kernel32.OpenMutexW(_MUTEX_SYNCHRONIZE, False, CONDUIT_WATCHER_MUTEX)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    except Exception:
        return False


def create_show_window_event(name=CONDUIT_SHOW_EVENT):
    """Create an auto-reset event that unelevated ConduitLauncher.exe can signal."""
    if os.name != 'nt':
        return None
    try:
        import pywintypes
        import win32event
        import win32security

        sid = _current_user_sid()
        # Allow SYSTEM/Admins full access, current user modify+sync only, and
        # Medium integrity so the unelevated launcher can signal elevated Conduit
        # across UIPI while blocking Low-integrity sandboxes.
        sddl = f'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;0x00100002;;;{sid})S:(ML;;NW;;;ME)'
        descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            sddl,
            win32security.SDDL_REVISION_1,
        )
        attributes = pywintypes.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = descriptor
        return win32event.CreateEvent(attributes, False, False, name)
    except Exception:
        logging.getLogger(__name__).debug('Could not create show-window wake event')
        return None


def signal_running_conduit_to_show(name=CONDUIT_SHOW_EVENT):
    """Signal an already-running Conduit instance to unhide and focus."""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, name)
        if not handle:
            return False
        try:
            return bool(kernel32.SetEvent(handle))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def close_show_window_event(handle):
    if not handle or os.name != 'nt':
        return
    try:
        if hasattr(handle, 'Close'):
            handle.Close()
        else:
            release_running_marker(handle)
    except Exception:
        pass


def _current_user_sid():
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        return win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        )
    finally:
        token.Close()


def _find(folder, name, executable, arguments=''):
    import pywintypes
    try:
        task = folder.GetTask(name)
    except pywintypes.com_error as error:
        code = error.excepinfo[5] if error.excepinfo else error.hresult
        if code == -2147024894:
            return None
        raise
    if not task_is_owned(task, executable, arguments):
        raise ValueError("Unexpected scheduled task.")
    return task


def _installed_path():
    from win32com.shell import shell, shellcon
    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAM_FILES, 0, 0)) / 'Conduit' / 'Conduit.exe'


def launch_installed_conduit_task():
    """Run the installed user's elevated Conduit launch task if present."""
    if os.name != 'nt':
        return False
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        executable = _installed_path()
        if not executable.is_file():
            return False
        sid = _current_user_sid()
        scheduler = win32com.client.Dispatch('Schedule.Service')
        scheduler.Connect()
        folder = scheduler.GetFolder('\\')
        task = _find(folder, TASK_PREFIX + sid, str(executable), '')
        if task is None:
            return False
        task.Run(None)
        return True
    except Exception:
        logging.getLogger(__name__).error('Could not launch Conduit scheduled task')
        return False
    finally:
        pythoncom.CoUninitialize()


def _stop_task(task):
    try:
        task.Stop(0)
    except Exception:
        pass


def stop_installed_watcher_task(*, wait_timeout=2.0):
    """Stop the installed configured-network watcher task if present."""
    if os.name != 'nt':
        return False
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        executable = _installed_path()
        if not executable.is_file():
            return False
        sid = _current_user_sid()
        scheduler = win32com.client.Dispatch('Schedule.Service')
        scheduler.Connect()
        folder = scheduler.GetFolder('\\')
        task = _find(folder, NETWORK_WATCHER_PREFIX + sid, str(executable), '--conduit-network-watcher')
        if task is None:
            return False
        _stop_task(task)
        deadline = time.monotonic() + max(0.0, wait_timeout)
        while is_watcher_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        return True
    except Exception:
        logging.getLogger(__name__).debug('Could not stop Conduit network watcher task')
        return False
    finally:
        pythoncom.CoUninitialize()


def start_installed_watcher_task():
    """Start the installed configured-network watcher task if not already running."""
    if os.name != 'nt' or is_watcher_running():
        return False
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        executable = _installed_path()
        if not executable.is_file():
            return False
        sid = _current_user_sid()
        scheduler = win32com.client.Dispatch('Schedule.Service')
        scheduler.Connect()
        folder = scheduler.GetFolder('\\')
        task = _find(folder, NETWORK_WATCHER_PREFIX + sid, str(executable), '--conduit-network-watcher')
        if task is None:
            return False
        task.Run(None)
        return True
    except Exception:
        logging.getLogger(__name__).warning('Could not start Conduit network watcher task')
        return False
    finally:
        pythoncom.CoUninitialize()


def run_startup_helper(arguments):
    if arguments not in (['enable'], ['manual'], ['configured'], ['remove'], ['read']):
        return 2
    # An elevated task may only execute the protected installed binary, never
    # a downloaded portable copy or a Python script in a user-writable checkout.
    if os.name != 'nt' or not getattr(sys, 'frozen', False):
        return 2
    import ctypes
    executable = Path(sys.executable).resolve()
    if executable != _installed_path().resolve() or not ctypes.windll.shell32.IsUserAnAdmin():
        return 2
    return _manage_tasks(arguments, str(executable))


def installed_startup(mode):
    """Settings may edit an existing installation, never register a preview as a launcher."""
    if os.name != 'nt' or mode not in ('read', 'manual', 'enable', 'configured'):
        return 2
    import ctypes
    executable = _installed_path()
    if not executable.is_file() or executable.resolve() != executable:
        return 2
    if mode != 'read' and not ctypes.windll.shell32.IsUserAnAdmin():
        return 5
    return _manage_tasks([mode], str(executable), require_existing=True)


def _manage_tasks(arguments, executable, *, require_existing=False):
    import win32com.client

    try:
        sid = _current_user_sid()
        scheduler = win32com.client.Dispatch('Schedule.Service')
        scheduler.Connect()
        folder = scheduler.GetFolder('\\')
        name = TASK_PREFIX + sid
        watcher_name = NETWORK_WATCHER_PREFIX + sid
        legacy_wifi_name = LEGACY_WIFI_PREFIX + sid
        if arguments == ['remove']:
            # Uninstall removes only Conduit's exact tasks, including those
            # registered by another admin on this installation.
            stopped_watcher = False
            for task in list(folder.GetTasks(1)):  # TASK_ENUM_HIDDEN
                if not task.Name.startswith(TASK_PREFIX):
                    continue
                is_watcher_task = False
                if task.Name.startswith(NETWORK_WATCHER_PREFIX):
                    expected_args = '--conduit-network-watcher'
                    is_watcher_task = True
                elif task.Name.startswith(LEGACY_WIFI_PREFIX):
                    expected_args = '--conduit-check-wifi'
                    is_watcher_task = True
                else:
                    expected_args = ''
                if task_is_owned(task, executable, expected_args):
                    if is_watcher_task:
                        _stop_task(task)
                        stopped_watcher = True
                    folder.DeleteTask(task.Name, 0)
            if stopped_watcher:
                deadline = time.monotonic() + 2.0
                while is_watcher_running() and time.monotonic() < deadline:
                    time.sleep(0.05)
            return 0
        existing = _find(folder, name, executable)
        if require_existing and existing is None:
            return 2
        watcher = _find(folder, watcher_name, executable, '--conduit-network-watcher')
        legacy_wifi = _find(folder, legacy_wifi_name, executable, '--conduit-check-wifi')
        if arguments == ['read']:
            if watcher is not None:
                return 'configured'
            return 'enable' if existing is not None and existing.Definition.Triggers.Count else 'manual'

        task = scheduler.NewTask(0)
        configure_startup_task(task, executable, sid, auto_start=arguments == ['enable'])
        # Only administrators/SYSTEM can edit either fixed action.
        security = f'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGX;;;{sid})'

        def register(key, definition):
            return folder.RegisterTaskDefinition(key, definition, 6, sid, None, 3, security)

        secondary = None
        registered_watcher = None
        if arguments == ['configured']:
            secondary = scheduler.NewTask(0)
            configure_network_watcher_task(secondary, executable, sid)
        previous = existing.Definition if existing is not None else None
        register(name, task)
        try:
            if secondary is not None:
                registered_watcher = register(watcher_name, secondary)
            elif watcher is not None:
                _stop_task(watcher)
                folder.DeleteTask(watcher_name, 0)
            if legacy_wifi is not None:
                _stop_task(legacy_wifi)
                folder.DeleteTask(legacy_wifi_name, 0)
        except Exception:
            if previous is not None:
                register(name, previous)
            else:
                folder.DeleteTask(name, 0)
            raise
        # Configured-network mode must listen right away (after install, update,
        # or a Settings change) instead of waiting for the next Windows sign-in.
        if registered_watcher is not None and not is_watcher_running():
            try:
                registered_watcher.Run(None)
            except Exception:
                logging.getLogger(__name__).warning('Could not immediately start network watcher task')
        if require_existing:
            return 0
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_LOCAL_MACHINE, r'Software\Conduit',
            access=winreg.KEY_SET_VALUE | winreg.KEY_WOW64_32KEY,
        ) as key:
            winreg.SetValueEx(key, 'LaunchTaskName', 0, winreg.REG_SZ, name)
        return 0
    except Exception:
        logging.getLogger(__name__).error('Could not access Conduit launch settings')
        return 3
