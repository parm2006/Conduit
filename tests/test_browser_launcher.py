"""Tests for unelevated Chrome wake launcher and overlay focus guard."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.browser_handoff import launcher
from app.gui import ConduitGUI
from app.server import ConduitServer


class BrowserLauncherTests(unittest.TestCase):
    def test_find_chrome_executable_checks_registry_and_rejects_non_chrome(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            chrome = Path(tmpdir) / "chrome.exe"
            chrome.write_bytes(b"")
            other = Path(tmpdir) / "not_chrome.exe"
            other.write_bytes(b"")

            class FakeKey:
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    return False

            def fake_open(_hive, _subkey):
                return FakeKey()

            fake_winreg = SimpleNamespace(
                HKEY_LOCAL_MACHINE=1,
                HKEY_CURRENT_USER=2,
                OpenKey=fake_open,
                QueryValueEx=lambda _k, _v: (f'"{other}"', 1),
            )
            with patch.object(launcher, "os") as fake_os, \
                 patch.object(launcher, "winreg", fake_winreg):
                fake_os.name = "nt"
                fake_os.path = os.path
                fake_os.environ = {}
                self.assertIsNone(launcher.find_chrome_executable())

            fake_winreg_good = SimpleNamespace(
                HKEY_LOCAL_MACHINE=1,
                HKEY_CURRENT_USER=2,
                OpenKey=fake_open,
                QueryValueEx=lambda _k, _v: (f'"{chrome}"', 1),
            )
            with patch.object(launcher, "os") as fake_os, \
                 patch.object(launcher, "winreg", fake_winreg_good):
                fake_os.name = "nt"
                fake_os.path = os.path
                fake_os.environ = {}
                self.assertEqual(launcher.find_chrome_executable(), str(chrome))

    def test_find_chrome_executable_falls_back_to_standard_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            chrome = Path(tmpdir) / "Google" / "Chrome" / "Application" / "chrome.exe"
            chrome.parent.mkdir(parents=True)
            chrome.write_bytes(b"")

            class FakeWinreg:
                HKEY_LOCAL_MACHINE = 1
                HKEY_CURRENT_USER = 2
                @staticmethod
                def OpenKey(*_args):
                    raise OSError("missing")

            with patch.object(launcher, "os") as fake_os, \
                 patch.object(launcher, "winreg", FakeWinreg):
                fake_os.name = "nt"
                fake_os.path = os.path
                fake_os.environ = {"ProgramFiles": tmpdir}
                self.assertEqual(launcher.find_chrome_executable(), str(chrome))

    def test_launch_chrome_unelevated_uses_com_and_fails_closed_when_elevated(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            chrome = Path(tmpdir) / "chrome.exe"
            chrome.write_bytes(b"")
            with patch.object(launcher.os, "name", "nt"), \
                 patch.object(launcher, "_launch_via_explorer_com", return_value=True) as com_mock, \
                 patch.object(launcher.subprocess, "Popen") as popen_mock:
                self.assertTrue(launcher.launch_chrome_unelevated(activate=False, chrome_path=str(chrome)))
                com_mock.assert_called_once_with(
                    str(chrome), arguments=launcher.WAKE_ARGUMENTS, show_cmd=launcher.SW_SHOWNOACTIVATE
                )
                popen_mock.assert_not_called()

            with patch.object(launcher.os, "name", "nt"), \
                 patch.object(launcher, "_launch_via_explorer_com", return_value=False), \
                 patch.object(launcher, "is_process_elevated", return_value=True), \
                 patch.object(launcher.subprocess, "Popen") as popen_mock:
                self.assertFalse(launcher.launch_chrome_unelevated(activate=True, chrome_path=str(chrome)))
                popen_mock.assert_not_called()

            with patch.object(launcher.os, "name", "nt"), \
                 patch.object(launcher, "_launch_via_explorer_com", return_value=False), \
                 patch.object(launcher, "is_process_elevated", return_value=False), \
                 patch.object(launcher.subprocess, "Popen") as popen_mock:
                self.assertTrue(launcher.launch_chrome_unelevated(activate=True, chrome_path=str(chrome)))
                popen_mock.assert_called_once()

    def test_wake_controller_enforces_cooldown(self):
        now = [100.0]
        calls = []
        controller = launcher.BrowserWakeController(
            cooldown_seconds=10.0,
            now=lambda: now[0],
            launch=lambda *, activate=True: calls.append(activate) or True,
        )
        self.assertTrue(controller.wake(activate=False))
        self.assertFalse(controller.wake(activate=False))
        now[0] += 10.0
        self.assertTrue(controller.wake(activate=True))
        self.assertEqual(calls, [False, True])

    def test_server_and_gui_reclaim_overlay_focus_during_local_browser_handoff(self):
        server = ConduitServer.__new__(ConduitServer)
        server._local_browser_handoff_until = 1e18
        with patch("app.server.foreground_window_is_chrome_or_self", return_value=True):
            self.assertTrue(server.is_local_browser_handoff_opening())
        with patch("app.server.foreground_window_is_chrome_or_self", return_value=False):
            self.assertFalse(server.is_local_browser_handoff_opening())

        returned = []
        overlay = Mock()
        gui = SimpleNamespace(
            overlay_active=True,
            overlay=overlay,
            server=SimpleNamespace(
                control_connected=True,
                is_local_browser_handoff_opening=lambda: True,
                _return_cursor_to_server=lambda: returned.append(True),
            ),
        )
        ConduitGUI.on_overlay_focus_out(gui, None)
        self.assertEqual(returned, [])
        overlay.lift.assert_called_once()
        overlay.focus_force.assert_called_once()
        overlay.grab_set.assert_called_once()


if __name__ == "__main__":
    unittest.main()
