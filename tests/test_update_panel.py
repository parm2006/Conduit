import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import customtkinter as ctk

from pathlib import Path
from app.update_panel import UpdatePanel
from app.updater import Download, Update
from app.version import get_build_commit, read_git_head_commit, release_channel_label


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

    def test_force_update_fetches_verifies_installs_and_closes_in_one_click(self):
        root = ctk.CTk()
        root.withdraw()
        same_release = Update(
            version='7.3.5',
            filename='Conduit-v7.3.5-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/Conduit-v7.3.5-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/SHA256SUMS.txt',
            size=1024,
        )
        downloaded = Download(Path('C:/tmp/Conduit-v7.3.5-Setup.exe'), '0' * 64, 1024)
        events = []
        on_close = Mock(side_effect=lambda: events.append('close'))
        try:
            with (
                patch('app.update_panel.check_for_updates', side_effect=[None, same_release]) as mock_check,
                patch('app.update_panel.download_update', return_value=downloaded) as mock_download,
                patch('app.update_panel.can_install', return_value=True),
                patch(
                    'app.update_panel.verified_installer',
                    side_effect=lambda d: (events.append('verify'), d.path)[1],
                ) as mock_verified,
                patch(
                    'app.update_panel.launch_installer',
                    side_effect=lambda d: events.append('launch'),
                ) as mock_launch,
                patch(
                    'app.update_panel.stop_installed_watcher_task',
                    side_effect=lambda: events.append('stop_watcher'),
                ) as mock_stop_watcher,
            ):
                panel = UpdatePanel(root, on_close=on_close)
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
            mock_verified.assert_called_once_with(downloaded)
            mock_launch.assert_called_once_with(downloaded)
            mock_stop_watcher.assert_called_once_with()
            on_close.assert_called_once_with()
            self.assertEqual(events, ['verify', 'launch', 'stop_watcher', 'close'])
            self.assertEqual(panel.update, same_release)
            self.assertEqual(panel.download, downloaded)
        finally:
            root.destroy()

    def test_download_refreshes_metadata_installs_and_closes_in_one_click(self):
        root = ctk.CTk()
        root.withdraw()
        stale = Update(
            version='7.3.5',
            filename='Conduit-v7.3.5-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/Conduit-v7.3.5-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/SHA256SUMS.txt',
            size=1000,
        )
        refreshed = Update(
            version='7.3.5',
            filename='Conduit-v7.3.5-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/Conduit-v7.3.5-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/SHA256SUMS.txt',
            size=2048,
        )
        downloaded = Download(Path('C:/tmp/Conduit-v7.3.5-Setup.exe'), '1' * 64, 2048)
        on_close = Mock()
        try:
            with (
                patch('app.update_panel.check_for_updates', side_effect=[stale, refreshed]) as mock_check,
                patch('app.update_panel.download_update', return_value=downloaded) as mock_download,
                patch('app.update_panel.can_install', return_value=True),
                patch('app.update_panel.verified_installer', return_value=downloaded.path) as mock_verified,
                patch('app.update_panel.launch_installer') as mock_launch,
                patch('app.update_panel.stop_installed_watcher_task') as mock_stop_watcher,
            ):
                panel = UpdatePanel(root, on_close=on_close)
                deadline = time.monotonic() + 3
                while (panel.busy or panel.timer is not None) and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertEqual(panel.update, stale)
                self.assertIsNone(panel.download)
                self.assertEqual(panel.action.cget('text'), 'Download & install')
                mock_download.assert_not_called()

                panel._download()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)

            self.assertEqual(mock_check.call_count, 2)
            mock_download.assert_called_once_with(refreshed)
            mock_verified.assert_called_once_with(downloaded)
            mock_launch.assert_called_once_with(downloaded)
            mock_stop_watcher.assert_called_once_with()
            on_close.assert_called_once_with()
            self.assertEqual(panel.update, refreshed)
            self.assertEqual(panel.download, downloaded)
        finally:
            root.destroy()

    def test_force_update_and_check_do_not_install_when_can_install_is_false(self):
        root = ctk.CTk()
        root.withdraw()
        newer = Update(
            version='7.3.6',
            filename='Conduit-v7.3.6-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.6/Conduit-v7.3.6-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.6/SHA256SUMS.txt',
            size=1024,
        )
        downloaded = Download(Path('C:/tmp/Conduit-v7.3.6-Setup.exe'), '2' * 64, 1024)
        on_close = Mock()
        try:
            with (
                patch('app.update_panel.check_for_updates', side_effect=[newer, newer, newer]),
                patch('app.update_panel.download_update', return_value=downloaded),
                patch('app.update_panel.can_install', return_value=False),
                patch('app.update_panel.verified_installer') as mock_verified,
                patch('app.update_panel.launch_installer') as mock_launch,
                patch('app.update_panel.stop_installed_watcher_task') as mock_stop_watcher,
            ):
                panel = UpdatePanel(root, on_close=on_close)
                deadline = time.monotonic() + 3
                while (panel.busy or panel.timer is not None) and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertEqual(panel.action.cget('text'), 'Download update')

                panel._download()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertIn(str(downloaded.path), panel.status.cget('text'))
                self.assertEqual(panel.action.cget('text'), 'Check again')

                panel.force_update()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertIn(str(downloaded.path), panel.status.cget('text'))
                self.assertEqual(panel.action.cget('text'), 'Check again')

            mock_verified.assert_not_called()
            mock_launch.assert_not_called()
            mock_stop_watcher.assert_not_called()
            on_close.assert_not_called()
        finally:
            root.destroy()

    def test_auto_install_failure_recovers_without_closing_conduit(self):
        root = ctk.CTk()
        root.withdraw()
        same_release = Update(
            version='7.3.5',
            filename='Conduit-v7.3.5-Setup.exe',
            url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/Conduit-v7.3.5-Setup.exe',
            checksum_url='https://github.com/parm2006/Conduit/releases/download/v7.3.5/SHA256SUMS.txt',
            size=1024,
        )
        downloaded = Download(Path('C:/tmp/Conduit-v7.3.5-Setup.exe'), '3' * 64, 1024)
        on_close = Mock()
        try:
            with (
                patch('app.update_panel.check_for_updates', side_effect=[None, same_release]),
                patch('app.update_panel.download_update', return_value=downloaded),
                patch('app.update_panel.can_install', return_value=True),
                patch('app.update_panel.verified_installer', return_value=downloaded.path),
                patch('app.update_panel.launch_installer', side_effect=OSError('blocked')),
                patch('app.update_panel.stop_installed_watcher_task') as mock_stop_watcher,
            ):
                panel = UpdatePanel(root, on_close=on_close)
                deadline = time.monotonic() + 3
                while (panel.busy or panel.timer is not None) and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)

                panel.force_update()
                deadline = time.monotonic() + 3
                while panel.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)

            mock_stop_watcher.assert_not_called()
            on_close.assert_not_called()
            self.assertEqual(panel.action.cget('state'), 'normal')
            self.assertEqual(panel.force_action.cget('state'), 'normal')
            self.assertEqual(panel.action.cget('text'), 'Check again')
            self.assertIn('verified installer', panel.status.cget('text'))
        finally:
            root.destroy()

    def test_channel_label_and_commit_id_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_dir = root / '.git'
            refs_dir = git_dir / 'refs' / 'heads'
            refs_dir.mkdir(parents=True)

            # Detached HEAD
            (git_dir / 'HEAD').write_text('ABCDEF0123456789\n', encoding='utf-8')
            self.assertEqual(read_git_head_commit(root), 'abcdef0')

            # Ref HEAD
            (git_dir / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
            (refs_dir / 'main').write_text('1234567890abcdef\n', encoding='utf-8')
            self.assertEqual(read_git_head_commit(root), '1234567')

            # Bundled BUILD_COMMIT.txt overrides git HEAD (frozen build path)
            bundle_app = root / '_internal' / 'app'
            bundle_app.mkdir(parents=True)
            (bundle_app / 'BUILD_COMMIT.txt').write_text('898ad7b', encoding='utf-8')
            self.assertEqual(
                get_build_commit(frozen=True, meipass=root / '_internal', module_file=root / 'app' / 'version.py'),
                '898ad7b',
            )
            # Invalid content is rejected cleanly
            (bundle_app / 'BUILD_COMMIT.txt').write_text('not-a-sha!', encoding='utf-8')
            self.assertIsNone(
                get_build_commit(frozen=True, meipass=root / '_internal', module_file=root / 'app' / 'version.py')
            )

        self.assertEqual(release_channel_label('7.3.5', commit='898ad7b'), 'Stable release (898ad7b)')
        self.assertEqual(
            release_channel_label('7.3.5-beta.1', commit='898ad7b'),
            'Preview and stable releases (898ad7b)',
        )
        root = ctk.CTk()
        root.withdraw()
        try:
            with (
                patch('app.update_panel.check_for_updates', return_value=None),
                patch('app.version.get_build_commit', return_value='abc1234'),
            ):
                panel = UpdatePanel(root, on_close=lambda: None)
                self.assertEqual(panel.channel_label.cget('text'), 'Stable release (abc1234)')
        finally:
            root.destroy()


if __name__ == '__main__':
    unittest.main()
