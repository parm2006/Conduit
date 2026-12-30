import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.startup import (
    LEGACY_WIFI_PREFIX,
    NETWORK_WATCHER_PREFIX,
    TASK_PREFIX,
    configure_network_watcher_task,
    configure_startup_task,
    run_startup_helper,
    task_is_owned,
)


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
        stack.enter_context(patch('app.startup.is_watcher_running', return_value=False))
        return scheduler, scheduler.GetFolder.return_value, registry

    @staticmethod
    def _not_found_error():
        import pywintypes

        return pywintypes.com_error(
            -2147352567, 'Exception occurred', (0, None, None, None, 0, -2147024894), None
        )

    def test_enable_and_manual_register_restricted_interactive_task(self):
        scheduler, folder, _registry = self.helper_context()
        folder.GetTask.side_effect = self._not_found_error()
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

    def test_configured_mode_registers_watcher_and_removes_legacy_wifi_task(self):
        scheduler, folder, registry = self.helper_context()
        existing = MagicMock()
        legacy_wifi = MagicMock()
        folder.GetTask.side_effect = [existing, self._not_found_error(), legacy_wifi]
        with patch('app.startup.task_is_owned', return_value=True):
            self.assertEqual(run_startup_helper(['configured']), 0)
        registry.assert_called_once()
        registered_names = [call.args[0] for call in folder.RegisterTaskDefinition.call_args_list]
        self.assertEqual(
            registered_names,
            [TASK_PREFIX + 'S-1-5-21-123', NETWORK_WATCHER_PREFIX + 'S-1-5-21-123'],
        )
        folder.DeleteTask.assert_called_once_with(LEGACY_WIFI_PREFIX + 'S-1-5-21-123', 0)
        folder.RegisterTaskDefinition.return_value.Run.assert_called_once_with(None)

    def test_read_reports_configured_enable_and_manual(self):
        from app.startup import installed_startup

        _scheduler, _folder, _registry = self.helper_context()
        launcher_with_trigger = MagicMock()
        launcher_with_trigger.Definition.Triggers.Count = 1
        launcher_manual = MagicMock()
        launcher_manual.Definition.Triggers.Count = 0
        watcher = MagicMock()
        with patch('pathlib.Path.is_file', return_value=True):
            with patch('app.startup._find', side_effect=[launcher_manual, watcher, None]):
                self.assertEqual(installed_startup('read'), 'configured')
            with patch('app.startup._find', side_effect=[launcher_with_trigger, None, None]):
                self.assertEqual(installed_startup('read'), 'enable')
            with patch('app.startup._find', side_effect=[launcher_manual, None, None]):
                self.assertEqual(installed_startup('read'), 'manual')

    def test_settings_only_edit_existing_installed_task(self):
        from app.startup import installed_startup

        scheduler, folder, registry = self.helper_context()
        with patch('pathlib.Path.is_file', return_value=True), patch('app.startup._find') as find:
            find.return_value = None
            self.assertEqual(installed_startup('manual'), 2)
            folder.RegisterTaskDefinition.assert_not_called()
            find.side_effect = [MagicMock(), None, None]
            self.assertEqual(installed_startup('enable'), 0)
            action = scheduler.NewTask.return_value.Actions.Create.return_value
            self.assertEqual(action.Path, r'C:\Program Files\Conduit\Conduit.exe')
            registry.assert_not_called()
            self.assertEqual(installed_startup('remove'), 2)
            self.assertEqual(installed_startup('wifi'), 2)
            with patch('ctypes.windll.shell32.IsUserAnAdmin', return_value=0):
                self.assertEqual(installed_startup('manual'), 5)
            folder.RegisterTaskDefinition.assert_called_once()

    def test_installer_modes_write_launch_task_name_even_when_task_exists(self):
        from app.startup import installed_startup

        _scheduler, _folder, registry = self.helper_context()
        for mode in ('manual', 'enable', 'configured'):
            with self.subTest(mode=mode), patch('app.startup._find', side_effect=[MagicMock(), None, None]):
                registry.reset_mock()
                self.assertEqual(run_startup_helper([mode]), 0)
                registry.assert_called_once()
        with patch('pathlib.Path.is_file', return_value=True), patch(
            'app.startup._find', side_effect=[MagicMock(), None, None]
        ):
            registry.reset_mock()
            self.assertEqual(installed_startup('enable'), 0)
            registry.assert_not_called()

    def test_manual_and_enable_delete_watcher_and_legacy_wifi_tasks(self):
        _scheduler, folder, _registry = self.helper_context()
        for mode in ('manual', 'enable'):
            folder.DeleteTask.reset_mock()
            watcher_task = MagicMock()
            legacy_wifi_task = MagicMock()
            with patch('app.startup._find', side_effect=[MagicMock(), watcher_task, legacy_wifi_task]):
                self.assertEqual(run_startup_helper([mode]), 0)
            watcher_task.Stop.assert_called_once_with(0)
            legacy_wifi_task.Stop.assert_called_once_with(0)
            deleted = [call.args[0] for call in folder.DeleteTask.call_args_list]
            self.assertEqual(
                deleted,
                [NETWORK_WATCHER_PREFIX + 'S-1-5-21-123', LEGACY_WIFI_PREFIX + 'S-1-5-21-123'],
            )

    def test_remove_includes_watcher_legacy_wifi_and_preserves_unrelated_tasks(self):
        _scheduler, folder, _registry = self.helper_context()
        owned_main = MagicMock()
        owned_main.Name = TASK_PREFIX + 'S-1-5-21-123'
        owned_watcher = MagicMock()
        owned_watcher.Name = NETWORK_WATCHER_PREFIX + 'S-1-5-21-123'
        owned_wifi = MagicMock()
        owned_wifi.Name = LEGACY_WIFI_PREFIX + 'S-1-5-21-123'
        unrelated = MagicMock()
        unrelated.Name = 'OtherTask'
        folder.GetTasks.return_value = [owned_main, owned_watcher, owned_wifi, unrelated]
        checked_args = []

        def _fake_owned(task, _exe, args=''):
            checked_args.append((task.Name, args))
            return True

        with patch('app.startup.task_is_owned', side_effect=_fake_owned):
            self.assertEqual(run_startup_helper(['remove']), 0)
        folder.GetTasks.assert_called_once_with(1)
        owned_watcher.Stop.assert_called_once_with(0)
        owned_wifi.Stop.assert_called_once_with(0)
        owned_main.Stop.assert_not_called()
        self.assertEqual(
            checked_args,
            [
                (owned_main.Name, ''),
                (owned_watcher.Name, '--conduit-network-watcher'),
                (owned_wifi.Name, '--conduit-check-wifi'),
            ],
        )
        self.assertEqual(
            [call.args[0] for call in folder.DeleteTask.call_args_list],
            [owned_main.Name, owned_watcher.Name, owned_wifi.Name],
        )

    def test_start_installed_watcher_task_initializes_com_and_runs_task(self):
        import pythoncom
        from app.startup import start_installed_watcher_task

        _scheduler, _folder, _registry = self.helper_context()
        watcher_task = MagicMock()
        with (
            patch('pathlib.Path.is_file', return_value=True),
            patch('app.startup._find', return_value=watcher_task),
            patch.object(pythoncom, 'CoInitialize') as co_init,
            patch.object(pythoncom, 'CoUninitialize') as co_uninit,
        ):
            self.assertTrue(start_installed_watcher_task())
        co_init.assert_called_once_with()
        watcher_task.Run.assert_called_once_with(None)
        co_uninit.assert_called_once_with()

    def test_stop_installed_watcher_task_stops_owned_task_and_handles_missing(self):
        from app.startup import stop_installed_watcher_task

        _scheduler, _folder, _registry = self.helper_context()
        watcher_task = MagicMock()
        with patch('pathlib.Path.is_file', return_value=True):
            with patch('app.startup._find', return_value=watcher_task):
                self.assertTrue(stop_installed_watcher_task(wait_timeout=0.05))
                watcher_task.Stop.assert_called_once_with(0)
            with patch('app.startup._find', return_value=None):
                self.assertFalse(stop_installed_watcher_task(wait_timeout=0.05))

    def test_show_window_event_roundtrip_and_missing_event(self):
        import uuid
        import win32event
        from app.startup import (
            close_show_window_event,
            create_show_window_event,
            signal_running_conduit_to_show,
        )

        event_name = f'Local\\ConduitShowWindowTest-{uuid.uuid4().hex}'
        self.assertFalse(signal_running_conduit_to_show(event_name))
        handle = create_show_window_event(event_name)
        self.assertIsNotNone(handle)
        try:
            self.assertEqual(
                win32event.WaitForSingleObject(handle, 0),
                win32event.WAIT_TIMEOUT,
            )
            self.assertTrue(signal_running_conduit_to_show(event_name))
            self.assertEqual(
                win32event.WaitForSingleObject(handle, 0),
                win32event.WAIT_OBJECT_0,
            )
        finally:
            close_show_window_event(handle)
        self.assertFalse(signal_running_conduit_to_show(event_name))

    def test_refuses_foreign_task_and_reports_scheduler_failures(self):
        _scheduler, folder, _registry = self.helper_context()
        with patch('app.startup.task_is_owned', return_value=False):
            self.assertEqual(run_startup_helper(['manual']), 3)
        folder.RegisterTaskDefinition.assert_not_called()
        folder.GetTasks.side_effect = RuntimeError('scheduler unavailable')
        self.assertEqual(run_startup_helper(['remove']), 3)

    def test_refuses_source_portable_non_admin_and_removed_wifi_commands(self):
        scheduler, _folder, _registry = self.helper_context()
        with patch('app.startup.sys.frozen', False):
            self.assertEqual(run_startup_helper(['enable']), 2)
        with patch('app.startup.sys.executable', r'C:\Downloads\Conduit.exe'):
            self.assertEqual(run_startup_helper(['enable']), 2)
        with patch('ctypes.windll.shell32.IsUserAnAdmin', return_value=0):
            self.assertEqual(run_startup_helper(['enable']), 2)
        for invalid in (['wifi'], ['check'], ['setup'], ['enable', '--program', 'other.exe']):
            self.assertEqual(run_startup_helper(invalid), 2)
        scheduler.Connect.assert_not_called()

    def test_manual_task_has_no_automatic_trigger(self):
        def unexpected_trigger(kind):
            self.fail('Manual launch must not register an automatic trigger')

        task = SimpleNamespace(
            RegistrationInfo=SimpleNamespace(),
            Principal=SimpleNamespace(),
            Settings=SimpleNamespace(),
            Triggers=SimpleNamespace(Create=unexpected_trigger),
            Actions=SimpleNamespace(Create=lambda kind: SimpleNamespace()),
        )
        configure_startup_task(task, r'C:\Program Files\Conduit\Conduit.exe', 'S-1-5-21-123', auto_start=False)

    def test_network_watcher_task_runs_headless_watcher_at_logon(self):
        trigger = SimpleNamespace()
        action = SimpleNamespace()
        task = SimpleNamespace(
            RegistrationInfo=SimpleNamespace(),
            Principal=SimpleNamespace(),
            Settings=SimpleNamespace(),
            Triggers=SimpleNamespace(Create=lambda kind: trigger),
            Actions=SimpleNamespace(Create=lambda kind: action, Item=lambda _idx: action),
        )
        configure_network_watcher_task(task, r'C:\Program Files\Conduit\Conduit.exe', 'S-1-5-21-123')
        self.assertEqual(task.Principal.UserId, 'S-1-5-21-123')
        self.assertEqual(task.Principal.LogonType, 3)
        self.assertEqual(task.Principal.RunLevel, 1)
        self.assertEqual(trigger.UserId, task.Principal.UserId)
        self.assertEqual(action.Path, r'C:\Program Files\Conduit\Conduit.exe')
        self.assertEqual(action.Arguments, '--conduit-network-watcher')
        self.assertEqual(task.Settings.MultipleInstances, 2)

    def test_cleanup_does_not_claim_tasks_for_other_executables_or_arguments(self):
        def task(path, arguments='', count=1):
            action = SimpleNamespace(Type=0, Path=path, Arguments=arguments)
            actions = SimpleNamespace(Count=count, Item=lambda index: action)
            return SimpleNamespace(Definition=SimpleNamespace(Actions=actions))

        exe = r'C:\Program Files\Conduit\Conduit.exe'
        self.assertTrue(task_is_owned(task(exe), exe))
        self.assertTrue(task_is_owned(task(exe, '--conduit-network-watcher'), exe, '--conduit-network-watcher'))
        self.assertFalse(task_is_owned(task(r'C:\Other\Conduit.exe'), exe))
        self.assertFalse(task_is_owned(task(exe, '--unexpected'), exe))
        self.assertFalse(task_is_owned(task(exe, count=2), exe))


if __name__ == '__main__':
    unittest.main()
