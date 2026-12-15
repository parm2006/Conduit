"""Installer-only, per-user elevated launch task. No restart/watchdog behavior."""

import os
import logging
from pathlib import Path
import sys


TASK_PREFIX = 'Conduit-Logon-'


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


WIFI_PREFIX = TASK_PREFIX + 'WiFi-'
CONDUIT_RUNNING_MUTEX = 'Local\\ConduitAppRunning'
_MUTEX_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5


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


# Setup never calls Wi-Fi APIs itself (keeps the installer free of raw
# wlanapi calls). Its "+ Current Wi-Fi" button writes this placeholder, which
# the installed helper resolves to the connected network. Keep in sync with
# CURRENT_WIFI_PLACEHOLDER in installer/Conduit.nsi.
CURRENT_WIFI_PLACEHOLDER = '(current Wi-Fi network)'


def _current_wifi_names():
    from app.wifi_startup import connected_ssids
    names = []
    for raw in connected_ssids():
        try:
            name = raw.decode('utf-8')
        except UnicodeDecodeError:
            continue
        if name and name not in names:
            names.append(name)
    return names


def _read_networks_file(path, *, current_names=None):
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError("Networks file was not found.")
    raw = file_path.read_bytes()
    if len(raw) > 8192:
        raise ValueError("Networks file is too large.")
    if raw.startswith(b'\xff\xfe') or b'\x00' in raw:
        text = raw.decode('utf-16-le').lstrip('\ufeff')
    else:
        text = raw.decode('utf-8-sig')
    from app.wifi_startup import validate_names
    names = [line for line in text.splitlines() if line != '']
    if CURRENT_WIFI_PLACEHOLDER in names:
        if names.count(CURRENT_WIFI_PLACEHOLDER) > 1:
            raise ValueError("That network is already listed.")
        names = [name for name in names if name != CURRENT_WIFI_PLACEHOLDER]
        try:
            detected = (current_names or _current_wifi_names)()
        except Exception:
            detected = []
        for name in detected:
            if name not in names and len(names) < 10:
                names.append(name)
        if not names:
            # Nothing to match (e.g. Ethernet only): fall back to manual
            # launch instead of failing the whole install.
            return []
    return validate_names(names)


def run_startup_helper(arguments, *, networks=None):
    is_wifi_file = (
        isinstance(arguments, list)
        and len(arguments) == 3
        and arguments[0] == 'wifi'
        and arguments[1] == '--networks-file'
        and isinstance(arguments[2], str)
        and bool(arguments[2])
    )
    if not is_wifi_file and arguments not in (
        ['enable'], ['manual'], ['remove'], ['setup'], ['wifi'], ['read'], ['check']
    ):
        return 2
    # An elevated task may only execute the protected installed binary, never
    # a downloaded portable copy or a Python script in a user-writable checkout.
    if os.name != 'nt' or not getattr(sys, 'frozen', False):
        return 2
    import ctypes
    executable = Path(sys.executable).resolve()
    if executable != _installed_path().resolve() or not ctypes.windll.shell32.IsUserAnAdmin():
        return 2
    if is_wifi_file:
        try:
            networks = _read_networks_file(arguments[2])
        except (OSError, ValueError):
            return 2
        arguments = ['wifi'] if networks else ['manual']
        if not networks:
            networks = None
    return _manage_tasks(arguments, str(executable), networks)


def _installed_path():
    from win32com.shell import shell, shellcon
    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAM_FILES, 0, 0)) / 'Conduit' / 'Conduit.exe'


def installed_startup(mode, networks=None):
    """Settings may edit an existing installation, never register a preview as a launcher."""
    if os.name != 'nt' or mode not in ('read', 'manual', 'enable', 'wifi'):
        return 2
    import ctypes
    executable = _installed_path()
    if not executable.is_file() or executable.resolve() != executable:
        return 2
    if mode != 'read' and not ctypes.windll.shell32.IsUserAnAdmin():
        return 5
    return _manage_tasks([mode], str(executable), networks, require_existing=True)


def _manage_tasks(arguments, executable, networks, *, require_existing=False):
    import win32api
    import win32com.client
    import win32security

    try:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(
                win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            )
        finally:
            token.Close()
        scheduler = win32com.client.Dispatch('Schedule.Service')
        scheduler.Connect()
        folder = scheduler.GetFolder('\\')
        name = TASK_PREFIX + sid
        if arguments == ['remove']:
            # Uninstall removes only Conduit's exact tasks, including those
            # registered by another admin on this installation.
            for task in list(folder.GetTasks(1)):  # TASK_ENUM_HIDDEN
                if not task.Name.startswith(TASK_PREFIX):
                    continue
                expected_args = '--conduit-check-wifi' if task.Name.startswith(WIFI_PREFIX) else ''
                if task_is_owned(task, executable, expected_args):
                    folder.DeleteTask(task.Name, 0)
            return 0
        from app.wifi_startup import configure_wifi_task, connected_ssids, matches, read_names
        existing = _find(folder, name, executable)
        if require_existing and existing is None:
            return 2
        wifi_name = WIFI_PREFIX + sid
        wifi = _find(folder, wifi_name, executable, '--conduit-check-wifi')
        if arguments == ['read']:
            if wifi is not None:
                return 'wifi', read_names(wifi)
            return ('enable' if existing is not None and existing.Definition.Triggers.Count else 'manual'), []
        if arguments == ['check']:
            if (
                wifi is not None
                and existing is not None
                and not is_conduit_running()
                and matches(read_names(wifi), connected_ssids())
            ):
                existing.Run(None)
            return 0
        installing = arguments == ['setup']
        if installing:
            from app.startup_panel import setup_dialog
            mode, networks = setup_dialog()
            arguments = [mode]
        task = scheduler.NewTask(0)
        configure_startup_task(task, executable, sid, auto_start=arguments == ['enable'])
        # Only administrators/SYSTEM can edit either fixed action.
        security = f'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGX;;;{sid})'
        def register(key, definition):
            folder.RegisterTaskDefinition(key, definition, 6, sid, None, 3, security)

        secondary = None
        if arguments == ['wifi']:
            secondary = scheduler.NewTask(0)
            configure_wifi_task(secondary, executable, sid, networks)
        previous = existing.Definition if existing is not None else None
        register(name, task)
        try:
            if secondary is not None:
                register(wifi_name, secondary)
            elif wifi is not None:
                folder.DeleteTask(wifi_name, 0)
        except Exception:
            if previous is not None:
                register(name, previous)
            else:
                folder.DeleteTask(name, 0)
            raise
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
