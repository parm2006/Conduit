import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from app.startup import configure_startup_task, task_is_owned, run_startup_helper, TASK_PREFIX


class StartupTests(unittest.TestCase):
    def helper_context(self):
        import win32com.client
        import win32com.shell.shell
        import win32security

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('app.startup.sys.frozen', True, create=True))
        stack.enter_context(patch('app.startup.sys.executable', r'C:\Program Files\Conduit\Conduit.exe'))
        stack.enter_context(patch('win32com.shell.shell.SHGetFolderPath', return_value=r'C:\Program Files'))
        stack.enter_context(patch('ctypes.windll.shell32.IsUserAnAdmin', return_value=1))
        stack.enter_context(patch('win32security.OpenProcessToken', return_value=MagicMock()))
        stack.enter_context(patch('win32security.GetTokenInformation', return_value=('sid',)))
        stack.enter_context(patch('win32security.ConvertSidToStringSid', return_value='S-1-5-21-123'))
        scheduler = MagicMock()
        stack.enter_context(patch('win32com.client.Dispatch', return_value=scheduler))
        registry = stack.enter_context(patch('winreg.CreateKeyEx'))
        stack.enter_context(patch('winreg.SetValueEx'))
        stack.enter_context(patch('app.startup.is_conduit_running', return_value=False))
        return scheduler, scheduler.GetFolder.return_value, registry

    def test_enable_and_manual_register_restricted_interactive_task(self):
        import pywintypes
        scheduler, folder, _registry = self.helper_context()
        # Schedule.Service wraps ERROR_FILE_NOT_FOUND in DISP_E_EXCEPTION.
        folder.GetTask.side_effect = pywintypes.com_error(
            -2147352567, 'Exception occurred', (0, None, None, None, 0, -2147024894), None
        )
        for operation, expected_triggers in [('enable', 1), ('manual', 0)]:
            scheduler.NewTask.return_value.reset_mock()
            self.assertEqual(run_startup_helper([operation]), 0)
            task = scheduler.NewTask.return_value
            self.assertEqual(task.Triggers.Create.call_count, expected_triggers)
            call = folder.RegisterTaskDefinition.call_args.args
            self.assertEqual(call[0], TASK_PREFIX + 'S-1-5-21-123')
            self.assertEqual(call[2:6], (6, 'S-1-5-21-123', None, 3))
            self.assertIn('(A;;GRGX;;;S-1-5-21-123)', call[6])
            self.assertNotIn('(A;;GA;;;S-1-5-21-123)', call[6])

    def test_settings_only_edit_existing_installed_task(self):
        from app.startup import installed_startup
        scheduler, folder, registry = self.helper_context()
        with patch('pathlib.Path.is_file', return_value=True), patch('app.startup._find') as find:
            find.return_value = None
            self.assertEqual(installed_startup('manual'), 2)
            folder.RegisterTaskDefinition.assert_not_called()
            find.side_effect = [MagicMock(), None]
            self.assertEqual(installed_startup('enable'), 0)
            action = scheduler.NewTask.return_value.Actions.Create.return_value
            self.assertEqual(action.Path, r'C:\Program Files\Conduit\Conduit.exe')
            registry.assert_not_called()
            self.assertEqual(installed_startup('remove'), 2)
            with patch('ctypes.windll.shell32.IsUserAnAdmin', return_value=0):
                self.assertEqual(installed_startup('manual'), 5)
            folder.RegisterTaskDefinition.assert_called_once()

    def test_installer_manual_and_enable_write_launch_task_name_even_when_task_exists(self):
        from app.startup import installed_startup
        _scheduler, _folder, registry = self.helper_context()
        for mode in ('manual', 'enable'):
            with self.subTest(mode=mode), patch('app.startup._find', side_effect=[MagicMock(), None]):
                registry.reset_mock()
                self.assertEqual(run_startup_helper([mode]), 0)
                registry.assert_called_once()
        with patch('pathlib.Path.is_file', return_value=True), patch('app.startup._find', side_effect=[MagicMock(), None]):
            registry.reset_mock()
            self.assertEqual(installed_startup('enable'), 0)
            registry.assert_not_called()

    def test_wifi_networks_file_supports_utf16le_utf8_and_fails_closed(self):
        import pywintypes
        from app.wifi_startup import read_names

        scheduler, folder, registry = self.helper_context()
        folder.GetTask.side_effect = pywintypes.com_error(
            -2147352567, 'Exception occurred', (0, None, None, None, 0, -2147024894), None
        )
        expected = ['Office & $() " <>', 'OMsLaw']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            utf16_file = root / 'wifi-utf16.txt'
            utf16_file.write_bytes(b'\xff\xfe' + ('\r\n'.join(expected) + '\r\n').encode('utf-16-le'))
            utf8_file = root / 'wifi-utf8.txt'
            utf8_file.write_text('\n'.join(expected) + '\n', encoding='utf-8')

            for path in (utf16_file, utf8_file):
                with self.subTest(path=path.name):
                    scheduler.NewTask.return_value.reset_mock()
                    registry.reset_mock()
                    self.assertEqual(run_startup_helper(['wifi', '--networks-file', str(path)]), 0)
                    registry.assert_called_once()
                    wifi_task = scheduler.NewTask.return_value
                    self.assertEqual(read_names(SimpleNamespace(Definition=wifi_task)), expected)

            empty_file = root / 'empty.txt'
            empty_file.write_text('\n\n', encoding='utf-8')
            dup_file = root / 'dup.txt'
            dup_file.write_text('OMsLaw\nOMsLaw\n', encoding='utf-8')
            missing_file = root / 'missing.txt'

            folder.RegisterTaskDefinition.reset_mock()
            for bad in (empty_file, dup_file, missing_file, root):
                with self.subTest(bad=bad.name):
                    self.assertEqual(run_startup_helper(['wifi', '--networks-file', str(bad)]), 2)
            folder.RegisterTaskDefinition.assert_not_called()

    def test_current_wifi_placeholder_is_resolved_by_the_installed_helper(self):
        from app.startup import CURRENT_WIFI_PLACEHOLDER, _read_networks_file

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'wifi.txt'
            path.write_bytes(b'\xff\xfe' + (
                'Office\r\n' + CURRENT_WIFI_PLACEHOLDER + '\r\n'
            ).encode('utf-16-le'))

            self.assertEqual(
                _read_networks_file(path, current_names=lambda: ['Home', 'Office']),
                ['Office', 'Home'],
            )
            self.assertEqual(
                _read_networks_file(path, current_names=lambda: []), ['Office'],
            )

            only = Path(directory) / 'only.txt'
            only.write_text(CURRENT_WIFI_PLACEHOLDER + '\n', encoding='utf-8')

            def unavailable():
                raise OSError('Wi-Fi is unavailable.')

            # Ethernet-only or Wi-Fi off: fall back to manual, never fail Setup.
            self.assertEqual(_read_networks_file(only, current_names=unavailable), [])
            self.assertEqual(
                _read_networks_file(only, current_names=lambda: ['Home']), ['Home'],
            )

            twice = Path(directory) / 'twice.txt'
            twice.write_text((CURRENT_WIFI_PLACEHOLDER + '\n') * 2, encoding='utf-8')
            with self.assertRaises(ValueError):
                _read_networks_file(twice, current_names=lambda: ['Home'])

    def test_undetectable_current_wifi_installs_manual_startup(self):
        scheduler, folder, registry = self.helper_context()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'wifi.txt'
            path.write_text('(current Wi-Fi network)\n', encoding='utf-8')
            with patch('app.startup._manage_tasks', return_value=0) as manage, \
                    patch('app.startup._current_wifi_names', return_value=[]):
                self.assertEqual(run_startup_helper(['wifi', '--networks-file', str(path)]), 0)
        self.assertEqual(manage.call_args.args[0], ['manual'])
        self.assertIsNone(manage.call_args.args[2])

    def test_remove_includes_hidden_tasks_and_preserves_unrelated_tasks(self):
        _scheduler, folder, _registry = self.helper_context()
        owned = MagicMock(Name=TASK_PREFIX + 'S-1-5-21-123')
        unrelated = MagicMock(Name='OtherTask')
        folder.GetTasks.return_value = [owned, unrelated]
        with patch('app.startup.task_is_owned', return_value=True):
            self.assertEqual(run_startup_helper(['remove']), 0)
        folder.GetTasks.assert_called_once_with(1)
        folder.DeleteTask.assert_called_once_with(owned.Name, 0)

    def test_refuses_foreign_task_and_reports_scheduler_failures(self):
        _scheduler, folder, _registry = self.helper_context()
        with patch('app.startup.task_is_owned', return_value=False):
            self.assertEqual(run_startup_helper(['manual']), 3)
        folder.RegisterTaskDefinition.assert_not_called()
        folder.GetTasks.side_effect = RuntimeError('scheduler unavailable')
        self.assertEqual(run_startup_helper(['remove']), 3)

    def test_refuses_source_portable_and_non_admin_registration(self):
        scheduler, _folder, _registry = self.helper_context()
        with patch('app.startup.sys.frozen', False):
            self.assertEqual(run_startup_helper(['enable']), 2)
        with patch('app.startup.sys.executable', r'C:\Downloads\Conduit.exe'):
            self.assertEqual(run_startup_helper(['enable']), 2)
        with patch('ctypes.windll.shell32.IsUserAnAdmin', return_value=0):
            self.assertEqual(run_startup_helper(['enable']), 2)
        self.assertEqual(run_startup_helper(['enable', '--program', 'other.exe']), 2)
        scheduler.Connect.assert_not_called()

    def test_wifi_check_only_launches_for_matching_connected_network(self):
        from app.wifi_startup import encode
        import base64
        _, folder, _ = self.helper_context()
        launcher, wifi = MagicMock(), MagicMock()
        wifi.Definition.Data = base64.b64encode(encode(['Office'])).decode()
        folder.GetTask.side_effect = [launcher, wifi] * 4
        with patch('app.startup.task_is_owned', return_value=True), patch(
                'app.wifi_startup.connected_ssids', side_effect=[[], [b'office'], OSError(), [b'Office']]):
            for expected in (0, 0, 3):
                self.assertEqual(run_startup_helper(['check']), expected)
                launcher.Run.assert_not_called()
            self.assertEqual(run_startup_helper(['check']), 0)
        launcher.Run.assert_called_once_with(None)
        folder.RegisterTaskDefinition.assert_not_called()

    def test_wifi_check_skips_launch_when_conduit_is_already_running(self):
        _, folder, _ = self.helper_context()
        launcher, wifi = MagicMock(), MagicMock()
        folder.GetTask.side_effect = [launcher, wifi]
        with patch('app.startup.task_is_owned', return_value=True), patch(
                'app.startup.is_conduit_running', return_value=True), patch(
                'app.wifi_startup.connected_ssids') as ssids:
            self.assertEqual(run_startup_helper(['check']), 0)
        ssids.assert_not_called()
        launcher.Run.assert_not_called()

    def test_manual_task_has_no_automatic_trigger(self):
        def unexpected_trigger(kind):
            self.fail('Manual launch must not register an automatic trigger')
        task = SimpleNamespace(
            RegistrationInfo=SimpleNamespace(), Principal=SimpleNamespace(),
            Settings=SimpleNamespace(), Triggers=SimpleNamespace(Create=unexpected_trigger),
            Actions=SimpleNamespace(Create=lambda kind: SimpleNamespace()),
        )
        configure_startup_task(task, r'C:\Program Files\Conduit\Conduit.exe', 'S-1-5-21-123', auto_start=False)

    def test_task_runs_only_at_this_users_logon_without_restart_or_time_limit(self):
        trigger = SimpleNamespace()
        action = SimpleNamespace()
        task = SimpleNamespace(
            RegistrationInfo=SimpleNamespace(), Principal=SimpleNamespace(),
            Settings=SimpleNamespace(),
            Triggers=SimpleNamespace(Create=lambda kind: trigger),
            Actions=SimpleNamespace(Create=lambda kind: action),
        )
        configure_startup_task(task, r'C:\Program Files\Conduit\Conduit.exe', 'S-1-5-21-123')
        self.assertEqual(task.Principal.UserId, 'S-1-5-21-123')
        self.assertEqual(task.Principal.LogonType, 3)  # Interactive token, no saved password
        self.assertEqual(task.Principal.RunLevel, 1)
        self.assertEqual(trigger.UserId, task.Principal.UserId)
        self.assertEqual(action.Path, r'C:\Program Files\Conduit\Conduit.exe')
        self.assertEqual(action.Arguments, '')
        self.assertEqual(task.Settings.ExecutionTimeLimit, 'PT0S')
        self.assertFalse(task.Settings.DisallowStartIfOnBatteries)
        self.assertFalse(task.Settings.StopIfGoingOnBatteries)
        self.assertEqual(task.Settings.MultipleInstances, 2)

    def test_cleanup_does_not_claim_tasks_for_other_executables_or_arguments(self):
        def task(path, arguments='', count=1):
            action = SimpleNamespace(Type=0, Path=path, Arguments=arguments)
            actions = SimpleNamespace(Count=count, Item=lambda index: action)
            return SimpleNamespace(Definition=SimpleNamespace(Actions=actions))
        exe = r'C:\Program Files\Conduit\Conduit.exe'
        self.assertTrue(task_is_owned(task(exe), exe))
        self.assertFalse(task_is_owned(task(r'C:\Other\Conduit.exe'), exe))
        self.assertFalse(task_is_owned(task(exe, '--unexpected'), exe))
        self.assertFalse(task_is_owned(task(exe, count=2), exe))


if __name__ == '__main__':
    unittest.main()
