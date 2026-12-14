"""Unelevated Chrome wake launcher for closed-browser handoff destinations."""

import ctypes
import logging
import os
import subprocess
import threading
import time

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows
    winreg = None

from .windows_drag import _is_chrome_process


logger = logging.getLogger(__name__)

CHROME_APP_PATHS_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
SHELL_WINDOWS_CLSID = "{9BA05972-F6A8-11CF-A442-00A0C90A8F39}"
SWC_DESKTOP = 8
SWFO_NEEDDISPATCH = 1
SW_SHOWNORMAL = 1
SW_SHOWNOACTIVATE = 4
WAKE_ARGUMENTS = "about:blank"


def _valid_chrome_path(candidate):
    if not isinstance(candidate, str):
        return None
    normalized = os.path.expandvars(candidate.strip().strip('"'))
    if not normalized or os.path.basename(normalized).lower() != "chrome.exe":
        return None
    if not os.path.isfile(normalized):
        return None
    return normalized


def find_chrome_executable():
    """Return the installed Google Chrome executable path on Windows, or None."""
    if os.name != "nt":
        return None
    if winreg is not None:
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, CHROME_APP_PATHS_SUBKEY) as key:
                    value, _kind = winreg.QueryValueEx(key, "")
                resolved = _valid_chrome_path(value)
                if resolved is not None:
                    return resolved
            except OSError:
                continue
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        base_dir = os.environ.get(env_name)
        if not base_dir:
            continue
        candidate = os.path.join(base_dir, "Google", "Chrome", "Application", "chrome.exe")
        resolved = _valid_chrome_path(candidate)
        if resolved is not None:
            return resolved
    return None


def is_process_elevated():
    """Return True when the current Windows process holds an admin token."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _launch_via_explorer_com(chrome_path, *, arguments=WAKE_ARGUMENTS, show_cmd=SW_SHOWNORMAL):
    """Ask the unelevated Explorer desktop shell to start Chrome at medium integrity."""
    import pythoncom
    import win32com.client

    initialized = False
    try:
        pythoncom.CoInitialize()
        initialized = True
        shell_windows = win32com.client.Dispatch(SHELL_WINDOWS_CLSID)
        result = shell_windows.FindWindowSW(0, 0, SWC_DESKTOP, 0, SWFO_NEEDDISPATCH)
        window = result[0] if isinstance(result, tuple) else result
        if window is None:
            return False
        application = window.Document.Application
        application.ShellExecute(chrome_path, arguments, "", "open", int(show_cmd))
        return True
    except Exception as error:
        logger.info("browser_handoff stage=explorer_wake_failed reason=%s", type(error).__name__)
        return False
    finally:
        if initialized:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def launch_chrome_unelevated(*, activate=True, chrome_path=None):
    """Start an unelevated Chrome blank window, failing closed if elevated without shell."""
    if os.name != "nt":
        return False
    resolved = _valid_chrome_path(chrome_path) if chrome_path is not None else find_chrome_executable()
    if resolved is None:
        logger.info("browser_handoff stage=wake_chrome_missing")
        return False
    show_cmd = SW_SHOWNORMAL if activate else SW_SHOWNOACTIVATE
    if _launch_via_explorer_com(resolved, arguments=WAKE_ARGUMENTS, show_cmd=show_cmd):
        return True
    if is_process_elevated():
        # Fail closed instead of spawning an elevated Chrome instance whose
        # extensions or profile would mismatch the user's desktop session.
        logger.warning("browser_handoff stage=wake_aborted reason=elevated_shell_unavailable")
        return False
    try:
        subprocess.Popen([resolved, WAKE_ARGUMENTS], close_fds=True)
        return True
    except Exception as error:
        logger.info("browser_handoff stage=wake_popen_failed reason=%s", type(error).__name__)
        return False


def foreground_window_is_chrome_or_self():
    """Return True when the current foreground HWND belongs to Chrome or this process."""
    if os.name != "nt":
        return True
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False
        if pid.value == os.getpid():
            return True
        return bool(_is_chrome_process(pid.value))
    except Exception:
        return False


class BrowserWakeController:
    """Rate-limited controller for waking a closed destination browser."""

    def __init__(self, *, cooldown_seconds=10.0, now=time.monotonic, launch=None):
        self.cooldown_seconds = float(cooldown_seconds)
        self.now = now
        self.launch = launch or launch_chrome_unelevated
        self._lock = threading.Lock()
        self._last_wake = None

    def wake(self, *, activate=True):
        """Launch a blank browser window at most once per cooldown interval."""
        with self._lock:
            current = self.now()
            if self._last_wake is not None and (current - self._last_wake) < self.cooldown_seconds:
                return False
            self._last_wake = current
        return bool(self.launch(activate=activate))
