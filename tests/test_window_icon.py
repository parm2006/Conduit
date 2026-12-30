import ctypes
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import customtkinter as ctk
import win32con
import win32gui
import win32ui
from PIL import Image

from app.window_icon import (
    APP_USER_MODEL_ID,
    app_icon_path,
    apply_win32_window_icons,
    apply_window_icon,
)


def _hicon_dimensions_and_signature(hicon):
    info = win32gui.GetIconInfo(hicon)
    hbm_mask, hbm_color = info[3], info[4]
    try:
        bmp = win32gui.GetObject(hbm_color) if hbm_color else win32gui.GetObject(hbm_mask)
        width, height = bmp.bmWidth, bmp.bmHeight
        hdc = win32gui.GetDC(0)
        dc = win32ui.CreateDCFromHandle(hdc)
        mem = dc.CreateCompatibleDC()
        cbmp = win32ui.CreateBitmap()
        cbmp.CreateCompatibleBitmap(dc, width, height)
        mem.SelectObject(cbmp)
        win32gui.DrawIconEx(
            mem.GetSafeHdc(), 0, 0, hicon, width, height, 0, None, win32con.DI_NORMAL
        )
        bits = cbmp.GetBitmapBits(True)
        img = Image.frombuffer("RGBA", (width, height), bits, "raw", "BGRA", 0, 1)
        pixels = list(img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata())
        non_transparent = sum(1 for _r, _g, _b, a in pixels if a > 0)
        purple_or_teal = sum(
            1 for r, g, b, a in pixels
            if a > 32 and ((r > 80 and b > 120) or (g > 110 and b > 110))
        )
        mem.DeleteDC()
        dc.DeleteDC()
        win32gui.ReleaseDC(0, hdc)
        win32gui.DeleteObject(cbmp.GetHandle())
        return width, height, non_transparent, purple_or_teal
    finally:
        if hbm_color:
            win32gui.DeleteObject(hbm_color)
        if hbm_mask:
            win32gui.DeleteObject(hbm_mask)


@unittest.skipUnless(sys.platform == "win32", "Windows-only icon verification")
class WindowIconTests(unittest.TestCase):
    def test_app_icon_path_points_to_existing_ico(self):
        path = app_icon_path()
        self.assertTrue(path.is_file())
        self.assertEqual(path.name, "app_icon.ico")
        self.assertEqual(APP_USER_MODEL_ID, "Conduit.Conduit")

    def test_root_window_sets_wm_and_class_icons_to_conduit_artwork(self):
        root = ctk.CTk()
        root.withdraw()
        try:
            self.assertTrue(apply_window_icon(root, is_root=True))
            root.resizable(False, False)
            self.assertTrue(apply_win32_window_icons(root))
            root.update_idletasks()

            wid = root.winfo_id()
            hwnd = ctypes.windll.user32.GetParent(wid) or wid
            send = ctypes.windll.user32.SendMessageW
            send.restype = ctypes.c_void_p
            get_class = ctypes.windll.user32.GetClassLongPtrW
            get_class.restype = ctypes.c_void_p

            wm_small = send(hwnd, 0x007F, 0, 0)
            wm_big = send(hwnd, 0x007F, 1, 0)
            cls_big = get_class(hwnd, -14)
            cls_small = get_class(hwnd, -34)

            self.assertTrue(wm_small)
            self.assertTrue(wm_big)
            self.assertTrue(cls_big)
            self.assertTrue(cls_small)
            # Class and window icons match our cached handles (not Tk's default feather).
            self.assertEqual(wm_small, cls_small)
            self.assertEqual(wm_big, cls_big)

            sw, sh, _s_nt, s_brand = _hicon_dimensions_and_signature(wm_small)
            bw, bh, _b_nt, b_brand = _hicon_dimensions_and_signature(wm_big)
            self.assertEqual((sw, sh), (16, 16))
            self.assertEqual((bw, bh), (32, 32))
            self.assertGreater(s_brand, 20)
            self.assertGreater(b_brand, 100)
        finally:
            for token in root.tk.call("after", "info"):
                root.tk.call("after", "cancel", token)
            root.destroy()

    def test_toplevel_schedules_reapply_after_customtkinter_timer(self):
        class FakeToplevel:
            def __init__(self):
                self.calls = []
                self.scheduled = []

            def winfo_exists(self):
                return True

            def iconbitmap(self, bitmap=None, default=None):
                self.calls.append((bitmap, default))

            def winfo_id(self):
                return 0

            def after(self, delay_ms, callback):
                self.scheduled.append((delay_ms, callback))
                return "after-id"

        fake = FakeToplevel()
        self.assertTrue(apply_window_icon(fake, is_root=False))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1], None)
        self.assertEqual(len(fake.scheduled), 1)
        self.assertEqual(fake.scheduled[0][0], 250)
        fake.scheduled[0][1]()
        self.assertEqual(len(fake.calls), 2)

    def test_gui_pairing_dialog_and_startup_dialog_wire_apply_window_icon(self):
        root = Path(__file__).resolve().parents[1]
        for rel, marker in (
            ("app/gui.py", "apply_window_icon(self, is_root=True)"),
            ("app/gui.py", "apply_win32_window_icons(self)"),
            ("app/gui.py", "apply_window_icon(self.overlay)"),
            ("app/gui.py", "apply_window_icon(dialog)"),
            ("app/gui.py", "set_process_app_user_model_id()"),
            ("app/pairing_dialog.py", "apply_window_icon(self.window)"),
            ("app/startup_panel.py", "set_process_app_user_model_id()"),
            ("app/startup_panel.py", "apply_window_icon(root, is_root=True)"),
            ("app/file_transfer/toast.py", "apply_window_icon(self.window)"),
            ("app/topology_toast.py", "apply_window_icon(self.window)"),
        ):
            text = (root / rel).read_text(encoding="utf-8")
            with self.subTest(file=rel, marker=marker):
                self.assertIn(marker, text)

    def test_apply_window_icon_returns_false_for_missing_file(self):
        class FakeWin:
            pass

        missing = Path(__file__).resolve().parent / "does-not-exist.ico"
        with patch("app.window_icon.apply_win32_window_icons") as win32_mock:
            self.assertFalse(apply_window_icon(FakeWin(), icon_path=missing))
        win32_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
