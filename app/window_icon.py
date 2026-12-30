"""Centralized Windows window, class, and taskbar icon helpers."""

from __future__ import annotations

import ctypes
from pathlib import Path
import sys


APP_USER_MODEL_ID = "Conduit.Conduit"

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x00000010
_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1
_GCLP_HICON = -14
_GCLP_HICONSM = -34
_SM_CXICON = 11
_SM_CYICON = 12
_SM_CXSMICON = 49
_SM_CYSMICON = 50

_WIN32_ICON_CACHE: dict[Path, tuple[int, int]] = {}


def app_icon_path() -> Path:
    """Return the path to the packaged Conduit ICO asset."""
    return Path(__file__).resolve().parent / "assets" / "app_icon.ico"


def set_process_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Assign an explicit Windows AppUserModelID for taskbar grouping."""
    if sys.platform != "win32":
        return False
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
        return True
    except (AttributeError, OSError):
        return False


def _load_win32_icons(path: Path) -> tuple[int, int] | None:
    resolved = path.resolve()
    cached = _WIN32_ICON_CACHE.get(resolved)
    if cached is not None:
        return cached
    if not resolved.is_file():
        return None
    try:
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int

        small_w = user32.GetSystemMetrics(_SM_CXSMICON) or 16
        small_h = user32.GetSystemMetrics(_SM_CYSMICON) or 16
        big_w = user32.GetSystemMetrics(_SM_CXICON) or 32
        big_h = user32.GetSystemMetrics(_SM_CYICON) or 32

        icon_str = str(resolved)
        hicon_small = user32.LoadImageW(
            None, icon_str, _IMAGE_ICON, small_w, small_h, _LR_LOADFROMFILE
        )
        hicon_big = user32.LoadImageW(
            None, icon_str, _IMAGE_ICON, big_w, big_h, _LR_LOADFROMFILE
        )
        if not hicon_small or not hicon_big:
            if hicon_small:
                user32.DestroyIcon(ctypes.c_void_p(hicon_small))
            if hicon_big:
                user32.DestroyIcon(ctypes.c_void_p(hicon_big))
            return None
        pair = (int(hicon_small), int(hicon_big))
        _WIN32_ICON_CACHE[resolved] = pair
        return pair
    except (AttributeError, OSError):
        return None


def _top_level_hwnd(window) -> int | None:
    try:
        wid = window.winfo_id()
    except Exception:
        return None
    if not wid:
        return None
    try:
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        parent = user32.GetParent(ctypes.c_void_p(wid))
        return int(parent or wid)
    except (AttributeError, OSError, TypeError, ValueError):
        return int(wid) if isinstance(wid, int) else None


def _set_class_long_ptr(user32, hwnd: int, index: int, value: int) -> None:
    setter = getattr(user32, "SetClassLongPtrW", None)
    if setter is not None:
        setter.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        setter.restype = ctypes.c_void_p
        setter(ctypes.c_void_p(hwnd), index, ctypes.c_void_p(value))
        return
    setter32 = user32.SetClassLongW
    setter32.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    setter32.restype = ctypes.c_ulong
    setter32(ctypes.c_void_p(hwnd), index, ctypes.c_long(value))


def apply_win32_window_icons(window, icon_path: Path | None = None) -> bool:
    """Set WM_SETICON and TkTopLevel class icons directly via Win32."""
    if sys.platform != "win32":
        return False
    path = Path(icon_path) if icon_path is not None else app_icon_path()
    icons = _load_win32_icons(path)
    if icons is None:
        return False
    hwnd = _top_level_hwnd(window)
    if not hwnd:
        return False
    hicon_small, hicon_big = icons
    try:
        user32 = ctypes.windll.user32
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = ctypes.c_void_p
        user32.SendMessageW(
            ctypes.c_void_p(hwnd), _WM_SETICON, _ICON_SMALL, ctypes.c_void_p(hicon_small)
        )
        user32.SendMessageW(
            ctypes.c_void_p(hwnd), _WM_SETICON, _ICON_BIG, ctypes.c_void_p(hicon_big)
        )
        _set_class_long_ptr(user32, hwnd, _GCLP_HICON, hicon_big)
        _set_class_long_ptr(user32, hwnd, _GCLP_HICONSM, hicon_small)
        return True
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def apply_window_icon(
    window,
    *,
    is_root: bool = False,
    icon_path: Path | None = None,
) -> bool:
    """Apply Conduit's icon to a Tk/CTk window and prevent feather/CTk icon leaks."""
    path = Path(icon_path) if icon_path is not None else app_icon_path()
    if not path.is_file():
        return False
    icon_str = str(path)

    def _apply_once() -> bool:
        applied = False
        try:
            exists = window.winfo_exists()
        except Exception:
            exists = True
        if not exists:
            return False
        if is_root:
            try:
                window.iconbitmap(default=icon_str)
                applied = True
            except Exception:
                pass
        try:
            window.iconbitmap(icon_str)
            applied = True
        except Exception:
            pass
        if apply_win32_window_icons(window, path):
            applied = True
        return applied

    applied = _apply_once()
    if not is_root:
        # CTkToplevel unconditionally schedules its own iconbitmap at 200 ms.
        try:
            window.after(250, _apply_once)
        except Exception:
            pass
    return applied
