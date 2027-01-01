"""A per-pixel-alpha, nonactivating, click-through Windows overlay.

Independent of the Tk root's visibility; all calls belong on the GUI thread.
"""


class WindowsMapOverlay:
    def __init__(self):
        import win32api
        import win32con
        import win32gui
        self.hwnd = None
        name = 'ConduitRemoteMonitorMap'
        instance = win32api.GetModuleHandle(None)
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = instance
        window_class.lpszClassName = name
        window_class.lpfnWndProc = win32gui.DefWindowProc
        try:
            win32gui.RegisterClass(window_class)
        except win32gui.error as error:
            if error.winerror != 1410:  # class already registered
                raise
        self.hwnd = win32gui.CreateWindowEx(
            win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT
            | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_TOPMOST,
            name, '', win32con.WS_POPUP, 0, 0, 1, 1, 0, 0, instance, None)

    def update(self, image, position):
        import ctypes
        from ctypes import wintypes
        import win32con
        import win32gui
        import win32ui
        screen_handle = win32gui.GetDC(0)
        screen = win32ui.CreateDCFromHandle(screen_handle)
        memory = screen.CreateCompatibleDC()
        bitmap = None
        old = None
        try:
            # UpdateLayeredWindow expects premultiplied BGRA pixels.
            pixels = image.convert('RGBa').tobytes('raw', 'BGRa')
            class BitmapInfo(ctypes.Structure):
                _fields_ = [('size', wintypes.DWORD), ('width', wintypes.LONG),
                            ('height', wintypes.LONG), ('planes', wintypes.WORD),
                            ('bits', wintypes.WORD), ('compression', wintypes.DWORD),
                            ('image_size', wintypes.DWORD), ('xppm', wintypes.LONG),
                            ('yppm', wintypes.LONG), ('used', wintypes.DWORD),
                            ('important', wintypes.DWORD)]
            info = BitmapInfo(ctypes.sizeof(BitmapInfo), image.width, -image.height, 1, 32)
            address = ctypes.c_void_p()
            create_dib = ctypes.windll.gdi32.CreateDIBSection
            create_dib.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
            create_dib.restype = wintypes.HBITMAP
            bitmap = create_dib(screen_handle, ctypes.byref(info), 0, ctypes.byref(address), None, 0)
            if not bitmap:
                raise ctypes.WinError()
            ctypes.memmove(address, pixels, len(pixels))
            old = win32gui.SelectObject(memory.GetSafeHdc(), bitmap)
            win32gui.UpdateLayeredWindow(self.hwnd, screen_handle, position, image.size,
                                        memory.GetSafeHdc(), (0, 0), 0,
                                        (win32con.AC_SRC_OVER, 0, 255, win32con.AC_SRC_ALPHA),
                                        win32con.ULW_ALPHA)
        finally:
            if old is not None:
                win32gui.SelectObject(memory.GetSafeHdc(), old)
            if bitmap is not None:
                win32gui.DeleteObject(bitmap)
            memory.DeleteDC()
            screen.DeleteDC()
            win32gui.ReleaseDC(0, screen_handle)

    def show(self):
        import win32con
        import win32gui
        win32gui.SetWindowPos(self.hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                             win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                             | win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW)

    def hide(self):
        import win32con
        import win32gui
        win32gui.ShowWindow(self.hwnd, win32con.SW_HIDE)

    def close(self):
        import win32gui
        if self.hwnd is not None:
            win32gui.DestroyWindow(self.hwnd)
            self.hwnd = None


class LayoutFlashOverlay:
    """Lazy, click-through top-left layout flash that auto-hides permanently."""

    def __init__(self, root, *, overlay_factory=None):
        self.root = root
        self._overlay_factory = overlay_factory
        self._overlay = None
        self._hide_after = None

    def flash(
        self,
        cells,
        active,
        primary_rect,
        *,
        duration_ms=None,
        caption=None,
    ):
        from app.remote_map import (
            LAYOUT_FLASH_CAPTION,
            LAYOUT_FLASH_DURATION_MS,
            layout_flash_position,
            render_layout_flash,
        )

        self.hide()
        if not cells:
            return False
        effective_duration = LAYOUT_FLASH_DURATION_MS if duration_ms is None else int(duration_ms)
        effective_caption = LAYOUT_FLASH_CAPTION if caption is None else caption
        side = max(120, min(220, round((primary_rect[2] - primary_rect[0]) * 0.10)))
        image = render_layout_flash(cells, active, side, caption=effective_caption)
        position = layout_flash_position(primary_rect, image.size)
        overlay = (self._overlay_factory or WindowsMapOverlay)()
        overlay.update(image, position)
        overlay.show()
        self._overlay = overlay
        self._hide_after = self.root.after(effective_duration, self.hide)
        return True

    def hide(self):
        token = self._hide_after
        self._hide_after = None
        if token is not None:
            try:
                self.root.after_cancel(token)
            except Exception:
                pass
        overlay = self._overlay
        self._overlay = None
        if overlay is not None:
            try:
                overlay.hide()
            except Exception:
                pass
            try:
                overlay.close()
            except Exception:
                pass


class CursorSpinnerOverlay:
    """Click-through purple loading wheel that follows the cursor until hidden."""

    def __init__(self, root, *, overlay_factory=None, cursor_pos_fn=None):
        self.root = root
        self._overlay_factory = overlay_factory
        self._cursor_pos_fn = cursor_pos_fn
        self._overlay = None
        self._tick_after = None
        self._timeout_after = None
        self._angle = 0.0
        self._frames = None

    def _get_cursor_pos(self):
        if callable(self._cursor_pos_fn):
            return self._cursor_pos_fn()
        import win32gui
        return win32gui.GetCursorPos()

    def _ensure_frames(self):
        if self._frames is None:
            from app.remote_map import render_cursor_spinner_frame
            # Pre-render 30 frames (12 deg/step) for smooth, zero-allocation 60fps ticks.
            self._frames = [render_cursor_spinner_frame(i * 12.0, size=44) for i in range(30)]
        return self._frames

    def start(self, *, max_duration_ms: int = 25000):
        self.stop()
        try:
            self._overlay = (self._overlay_factory or WindowsMapOverlay)()
            self._angle = 0
            self._step()
            self._timeout_after = self.root.after(int(max_duration_ms), self.stop)
            return True
        except Exception:
            self.stop()
            return False

    def _step(self):
        self._tick_after = None
        if self._overlay is None:
            return
        try:
            frames = self._ensure_frames()
            frame = frames[int(self._angle) % len(frames)]
            self._angle = (int(self._angle) + 1) % len(frames)
            cx, cy = self._get_cursor_pos()
            pos = (int(cx - frame.width // 2), int(cy - frame.height // 2))
            self._overlay.update(frame, pos)
            self._overlay.show()
            self._tick_after = self.root.after(16, self._step)
        except Exception:
            self.stop()

    def stop(self):
        for attr in ("_tick_after", "_timeout_after"):
            token = getattr(self, attr, None)
            setattr(self, attr, None)
            if token is not None:
                try:
                    self.root.after_cancel(token)
                except Exception:
                    pass
        overlay = self._overlay
        self._overlay = None
        if overlay is not None:
            try:
                overlay.hide()
            except Exception:
                pass
            try:
                overlay.close()
            except Exception:
                pass
