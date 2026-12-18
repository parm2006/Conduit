import time
import unittest
from unittest.mock import patch
import customtkinter as ctk

from pathlib import Path
from app.update_panel import UpdatePanel
from app.updater import Download, Update


class UpdatePanelTests(unittest.TestCase):
    def test_offline_check_recovers_without_blocking_tk(self):
        root = ctk.CTk()
        root.withdraw()
        try:
            with patch('app.update_panel.check_for_updates', side_effect=OSError('offline')):
                panel = UpdatePanel(root, on_close=lambda: None)
                panel.check()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(.01)
            self.assertFalse(panel.busy)
            self.assertIn('Could not check', panel.status.cget('text'))
            self.assertEqual(panel.action.cget('state'), 'normal')
            self.assertEqual(panel.force_action.cget('state'), 'normal')
        finally:
            root.destroy()

    def test_force_update_fetches_and_verifies_same_version_release(self):
        root = ctk.CTk()
        root.withdraw()
        same_release = Update(
            version='7.3.3',
            filename='Conduit-v7.3.3-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.3/Conduit-v7.3.3-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.3/SHA256SUMS.txt',
            size=1024,
        )
        downloaded = Download(Path('C:/tmp/Conduit-v7.3.3-Setup.exe'), '0' * 64, 1024)
        try:
            with (
                patch('app.update_panel.check_for_updates', side_effect=[None, same_release]) as mock_check,
                patch('app.update_panel.download_update', return_value=downloaded) as mock_download,
                patch('app.update_panel.can_install', return_value=True),
            ):
                panel = UpdatePanel(root, on_close=lambda: None)
                # Finish initial automatic check
                deadline = time.monotonic() + 3
                while (panel.busy or panel.timer is not None) and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                panel.force_update()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)

            self.assertEqual(mock_check.call_count, 2)
            self.assertEqual(mock_check.call_args_list[1].kwargs, {'allow_same_version': True})
            mock_download.assert_called_once_with(same_release)
            self.assertEqual(panel.update, same_release)
            self.assertEqual(panel.download, downloaded)
            self.assertEqual(panel.action.cget('text'), 'Install update')
            self.assertEqual(panel.force_action.cget('state'), 'normal')
        finally:
            root.destroy()

    def test_download_refreshes_release_metadata_before_downloading(self):
        root = ctk.CTk()
        root.withdraw()
        stale = Update(
            version='7.3.4',
            filename='Conduit-v7.3.4-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.4/Conduit-v7.3.4-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.4/SHA256SUMS.txt',
            size=1000,
        )
        refreshed = Update(
            version='7.3.4',
            filename='Conduit-v7.3.4-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.4/Conduit-v7.3.4-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.4/SHA256SUMS.txt',
            size=2048,
        )
        downloaded = Download(Path('C:/tmp/Conduit-v7.3.4-Setup.exe'), '1' * 64, 2048)
        try:
            with (
                patch('app.update_panel.check_for_updates', side_effect=[stale, refreshed]) as mock_check,
                patch('app.update_panel.download_update', return_value=downloaded) as mock_download,
                patch('app.update_panel.can_install', return_value=True),
            ):
                panel = UpdatePanel(root, on_close=lambda: None)
                deadline = time.monotonic() + 3
                while (panel.busy or panel.timer is not None) and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertEqual(panel.update, stale)
                self.assertIsNone(panel.download)
                mock_download.assert_not_called()

                panel._download()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)

            self.assertEqual(mock_check.call_count, 2)
            mock_download.assert_called_once_with(refreshed)
            self.assertEqual(panel.update, refreshed)
            self.assertEqual(panel.download, downloaded)
        finally:
            root.destroy()


if __name__ == '__main__':
    unittest.main()
