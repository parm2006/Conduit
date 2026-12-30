import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import customtkinter as ctk

from app.update_navigation import UpdateNavigation, _settings_icon


class AddressTests(unittest.TestCase):
    def test_active_slots_survive_disconnect_and_ip_change(self):
        from app.ip_panel import live_addresses

        sock = SimpleNamespace(getsockname=lambda: ('192.0.2.1', 28903))
        session = SimpleNamespace(slot=2, peer_address='192.0.2.8', control_lane=SimpleNamespace(sock=sock))
        sessions = [session]
        registry = SimpleNamespace(ready_sessions=lambda: sessions)
        app = SimpleNamespace(server=SimpleNamespace(session_registry=registry))
        local = lambda: '192.0.2.4'
        self.assertEqual(live_addresses(app, local), [('Server · This PC', '192.0.2.1'), ('Client 2', '192.0.2.8')])
        session.peer_address = '192.0.2.9'
        self.assertEqual(live_addresses(app, local)[1], ('Client 2', '192.0.2.9'))
        sessions.clear()
        self.assertEqual(live_addresses(app, local), [('Server · This PC', '192.0.2.4')])

    def test_client_uses_live_socket_and_forgets_disconnected_server(self):
        from app.ip_panel import live_addresses

        sock = SimpleNamespace(getsockname=lambda: ('192.0.2.2', 50123), getpeername=lambda: ('192.0.2.1', 28903))
        control = SimpleNamespace(sock=sock, session_info={'slot': 2})
        app = SimpleNamespace(client=SimpleNamespace(_all_lanes_live=lambda: True, control_network=control))
        local = lambda: '192.0.2.3'
        self.assertEqual(live_addresses(app, local), [('Server', '192.0.2.1'), ('Client 2 · This PC', '192.0.2.2')])
        control.sock = None
        self.assertEqual(live_addresses(app, local), [('This PC · IPv4', '192.0.2.3')])

    def test_live_machine_info_includes_names_ips_and_macs(self):
        from app.ip_panel import live_machine_info

        sock = SimpleNamespace(getsockname=lambda: ('192.0.2.1', 28903))
        session = SimpleNamespace(
            slot=1,
            windows_name='ParthSurface',
            peer_address='192.0.2.8',
            peer_mac='CC:F4:11:5F:82:FB',
            control_lane=SimpleNamespace(sock=sock),
        )
        server_app = SimpleNamespace(
            server=SimpleNamespace(session_registry=SimpleNamespace(ready_sessions=lambda: [session]))
        )
        rows = live_machine_info(
            server_app,
            lambda: '192.0.2.4',
            local_name='ParthPC',
            mac_lookup=lambda ip: 'B8:9A:2A:12:AD:9F' if ip == '192.0.2.1' else None,
        )
        self.assertEqual(
            rows,
            [
                {'role_label': 'Server · This PC', 'name': 'ParthPC', 'ip': '192.0.2.1', 'mac': 'B8:9A:2A:12:AD:9F'},
                {'role_label': 'Client 1', 'name': 'ParthSurface', 'ip': '192.0.2.8', 'mac': 'CC:F4:11:5F:82:FB'},
            ],
        )

        client_sock = SimpleNamespace(getsockname=lambda: ('192.0.2.8', 55000), getpeername=lambda: ('192.0.2.1', 28903))
        client_control = SimpleNamespace(
            sock=client_sock,
            session_info={
                'slot': 1,
                'server_windows_name': 'ParthPC',
                'server_mac_address': 'B8:9A:2A:12:AD:9F',
            },
        )
        client_app = SimpleNamespace(
            client=SimpleNamespace(
                _all_lanes_live=lambda: True,
                control_network=client_control,
                windows_name='ParthSurface',
            )
        )
        client_rows = live_machine_info(
            client_app,
            lambda: '192.0.2.8',
            local_name='ParthSurface',
            mac_lookup=lambda ip: 'CC:F4:11:5F:82:FB' if ip == '192.0.2.8' else None,
        )
        self.assertEqual(
            client_rows,
            [
                {'role_label': 'Server', 'name': 'ParthPC', 'ip': '192.0.2.1', 'mac': 'B8:9A:2A:12:AD:9F'},
                {'role_label': 'Client 1 · This PC', 'name': 'ParthSurface', 'ip': '192.0.2.8', 'mac': 'CC:F4:11:5F:82:FB'},
            ],
        )

        idle_rows = live_machine_info(
            SimpleNamespace(),
            lambda: '192.0.2.5',
            local_name='ParthPC',
            mac_lookup=lambda ip: 'B8:9A:2A:12:AD:9F',
        )
        self.assertEqual(
            idle_rows,
            [{'role_label': 'This PC', 'name': 'ParthPC', 'ip': '192.0.2.5', 'mac': 'B8:9A:2A:12:AD:9F'}],
        )


class UpdateNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = ctk.CTk()
        cls.root.withdraw()
        cls.root.update()

    @classmethod
    def tearDownClass(cls):
        for token in cls.root.tk.call('after', 'info'):
            cls.root.tk.call('after', 'cancel', token)
        cls.root.destroy()

    def setUp(self):
        self.check_patch = patch('app.update_panel.check_for_updates', return_value=None)
        self.check_patch.start()
        self.addCleanup(self.check_patch.stop)
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(0, weight=1)
        self.roles = ctk.CTkTabview(self.root)
        self.roles.grid(row=0, column=0, sticky='nsew')
        self.roles.add('Server (Host)')
        self.roles.add('Client')
        with patch('app.update_panel.can_install', return_value=False):
            self.navigation = UpdateNavigation(self.root, self.roles, on_close=lambda: None)

    def tearDown(self):
        self.navigation.panel.destroy()
        self.navigation.page.destroy()
        self.navigation.destroy()
        self.roles.destroy()

    def deliver(self, result=None, error=None, operation='check'):
        panel = self.navigation.panel
        panel.busy = True
        panel.results.put((operation, result, error))
        panel._poll()

    def test_settings_back_visits_categories_before_returning_to_role(self):
        nav = self.navigation
        nav.show()
        self.assertNotIn('Updates', nav.categories)
        self.assertIs(nav.panel.master, nav.menu)
        self.assertEqual(nav.panel.cget('fg_color'), 'transparent')
        self.assertEqual(nav.back.pack_info()['anchor'], 'e')
        for title in ('Configured networks', 'Startup', 'Machine info', 'Remote video', 'Browser handoff'):
            nav.categories[title].invoke()
            self.assertFalse(nav.menu.winfo_manager())
            self.assertTrue(nav.sections[title].winfo_manager())
            nav.back.invoke()
            self.assertTrue(nav.menu.winfo_manager())
            self.assertFalse(self.roles.grid_info())
        nav.back.invoke()
        self.assertTrue(self.roles.grid_info())

    def test_categories_include_machine_info(self):
        nav = self.navigation
        nav.show()
        self.assertIn('Machine info', nav.categories)
        self.assertNotIn('IP addresses', nav.categories)

    def test_video_options_persist_on_save(self):
        import tempfile
        from app.preferences import UserPreferences
        panel = self.navigation.sections['Remote video']
        with tempfile.TemporaryDirectory() as directory:
            panel.preferences = UserPreferences(directory)
            self.assertEqual(panel.preferences.video_options(), (False, 14000))
            panel.pointer.set('Client cursor')
            panel.quality.set('Detail')
            panel.compatibility.select()
            panel._save()
            self.assertEqual(UserPreferences(directory).video_options(), (True, 22000))
            self.assertTrue(UserPreferences(directory).video_compatibility())

    def test_inline_updates_and_categories_fit_above_back(self):
        nav = self.navigation
        self.root.geometry('400x650')
        self.root.deiconify()
        try:
            nav.show()
            self.root.update_idletasks()
            bottom = nav.panel.winfo_rooty() + nav.panel.winfo_height()
            for category in nav.categories.values():
                self.assertTrue(category.winfo_ismapped())
                self.assertGreaterEqual(category.winfo_rooty(), bottom)
                bottom = category.winfo_rooty() + category.winfo_height()
            self.assertGreaterEqual(nav.back.winfo_rooty(), bottom)
            self.assertGreater(nav.back.winfo_x(), nav.page.winfo_width() / 2)
        finally:
            self.root.withdraw()

    @patch('app.startup_panel.installed_startup')
    def test_edit_startup_without_running_setup(self, installed):
        installed.side_effect = ['configured', 0, 'manual']
        nav = self.navigation
        nav.show()
        nav.open_section('Startup')
        panel = nav.active
        self.assertEqual(panel.choice.get(), 'Configured networks only')
        self.assertTrue(panel.enabled.get())
        panel.enabled.set(False)
        panel.save.invoke()
        installed.assert_called_with('manual')
        nav.go_back()
        nav.open_section('Startup')
        self.assertFalse(panel.enabled.get())
        self.assertEqual(panel.choice.get(), 'Configured networks only')

    def test_back_preserves_each_selected_role_and_existing_widgets(self):
        for role in ('Server (Host)', 'Client'):
            self.roles.set(role)
            original = self.roles.tab(role)
            self.navigation.button.invoke()
            self.assertEqual(self.roles.grid_info(), {})
            self.assertTrue(self.navigation.page.grid_info())
            self.navigation.back.invoke()
            self.assertEqual(self.roles.get(), role)
            self.assertIs(self.roles.tab(role), original)
            self.assertTrue(self.roles.grid_info())
            self.assertEqual(self.navigation.page.grid_info(), {})

    def test_status_never_claims_unknown_or_failed_check_is_current(self):
        self.assertIn('not checked', self.navigation.description.get())
        self.deliver()
        self.assertIn('✓', self.navigation.description.get())
        self.deliver(error=OSError('offline'))
        self.assertIn('failed', self.navigation.description.get())
        self.assertNotIn('✓', self.navigation.description.get())
        self.assertIn('Could not check', self.navigation.panel.status.cget('text'))

    def test_available_download_and_install_error_keep_update_attention(self):
        update = SimpleNamespace(version='99.0')
        self.deliver(update)
        self.assertIn('!', self.navigation.description.get())
        self.assertEqual(self.navigation.notification.cget('fg_color'), '#f4cc58')
        self.assertEqual(self.navigation.panel.action.cget('text'), 'Download update')
        self.deliver(error=OSError('offline'), operation='download')
        self.assertIn('!', self.navigation.description.get())
        self.assertIn('failed', self.navigation.description.get())

    def test_checking_is_reported_before_worker_completes(self):
        with patch('app.update_panel.threading.Thread'):
            self.navigation.panel.check()
        self.assertIn('Checking', self.navigation.description.get())
        self.navigation.panel.after_cancel(self.navigation.panel.timer)
        self.navigation.panel.timer = None

    def test_footer_and_keyboard_activation(self):
        self.assertEqual(str(self.navigation.button._canvas.cget('takefocus')), '1')
        self.assertTrue(self.navigation.button._canvas.bind('<Return>'))
        self.assertTrue(self.navigation.button._canvas.bind('<space>'))
        self.assertEqual(self.navigation.place_info()['anchor'], 'se')
        self.assertIs(self.navigation.master, self.roles)
        self.assertEqual(self.navigation.button.pack_info()['side'], 'right')
        self.assertEqual(set(self.roles._tab_dict), {'Server (Host)', 'Client'})

    def test_install_failure_preserves_verified_update_and_reports_error(self):
        self.deliver(SimpleNamespace(version='99.0'))
        panel = self.navigation.panel
        panel.download = SimpleNamespace(path='verified-setup.exe')
        with patch('app.update_panel.messagebox.askyesno', return_value=True), \
                patch('app.update_panel.verified_installer', side_effect=OSError('missing')), \
                patch('app.update_panel.launch_installer') as launch:
            panel._install()
        launch.assert_not_called()
        self.assertIn('failed', self.navigation.description.get())
        self.assertIn('verified installer', panel.status.cget('text'))

    def test_shortcut_stays_inside_panel_at_different_sizes_and_scaling(self):
        self.root.deiconify()
        try:
            for scaling in (1.0, 1.5, 2.0):
                ctk.set_widget_scaling(scaling)
                for size in ('400x650', '600x850'):
                    self.root.geometry(size)
                    self.root.update()
                    self.root.update_idletasks()
                    footer = self.navigation
                    self.assertGreaterEqual(footer.winfo_y(), 0)
                    self.assertLessEqual(footer.winfo_y() + footer.winfo_height(), self.roles.winfo_height())
                    self.assertLessEqual(footer.winfo_y() + footer.winfo_height(), self.root.winfo_height())
                    self.assertLessEqual(self.navigation.button.winfo_x() + self.navigation.button.winfo_width(), footer.winfo_width())
        finally:
            ctk.set_widget_scaling(1.0)
            self.root.withdraw()


    def test_critical_release_changes_only_dot(self):
        icon = self.navigation.button.cget('image')
        self.deliver(SimpleNamespace(version='99.0', critical=True))
        self.assertEqual(self.navigation.notification.cget('fg_color'), '#f05252')
        self.assertIs(self.navigation.button.cget('image'), icon)

    def test_only_status_icon_with_requested_colors(self):
        for state, available, icon, color in (
            ('unknown', False, '?', '#a0a0a0'),
            ('checking', False, '?', '#a0a0a0'),
            ('current', False, '✓', '#42ce76'),
            ('available', True, '!', '#f4cc58'),
            ('error', False, '?', '#a0a0a0'),
        ):
            self.navigation._status_changed(state, available)
            self.assertIsInstance(self.navigation.button.cget('image'), ctk.CTkImage)
            self.assertEqual(self.navigation.notification.cget('fg_color'), color)
            self.assertTrue(self.navigation.notification.place_info())
        self.navigation.button.event_generate('<Enter>')
        self.navigation.button.event_generate('<FocusIn>')
        self.root.update_idletasks()
        self.assertFalse(any(isinstance(child, __import__('tkinter').Toplevel)
                             for child in self.navigation.winfo_children()))

    def test_source_copy_checks_automatically_without_install_permission(self):
        panel = self.navigation.panel
        self.assertIsNotNone(panel.timer)
        with patch('app.update_panel.threading.Thread'):
            self.root.update()
        self.assertTrue(panel.busy)
        self.assertIsInstance(self.navigation.button.cget('image'), ctk.CTkImage)

    def test_settings_icon_is_solid_neutral_gray(self):
        icon = _settings_icon()
        image = icon._light_image
        self.assertEqual(image.getpixel((48, 48))[3], 0)
        r, g, b, a = image.getpixel((48, 22))
        self.assertEqual(a, 255)
        self.assertGreaterEqual(r, 140)
        self.assertLessEqual(r, 220)
        self.assertLessEqual(max(r, g, b) - min(r, g, b), 16)
        pixels = image.get_flattened_data() if hasattr(image, 'get_flattened_data') else image.getdata()
        for pr, pg, pb, pa in pixels:
            if pa > 0:
                self.assertLessEqual(max(pr, pg, pb) - min(pr, pg, pb), 16)

    def test_update_available_status_uses_yellow_or_red_never_blue(self):
        from app.gui import ConduitGUI

        gui = ConduitGUI.__new__(ConduitGUI)
        gui._set_status = Mock()
        gui.update_panel = SimpleNamespace(update=SimpleNamespace(critical=False))

        gui._on_update_available("99.0")
        args, kwargs = gui._set_status.call_args
        self.assertEqual(args[1], "#f4cc58")
        self.assertNotIn("cyan", args[1].lower())
        self.assertNotIn("blue", args[1].lower())
        self.assertIn("99.0", args[0])

        gui._set_status.reset_mock()
        gui.update_panel = SimpleNamespace(update=SimpleNamespace(critical=True))
        gui._on_update_available("99.1")
        args, kwargs = gui._set_status.call_args
        self.assertEqual(args[1], "#f05252")
        self.assertIn("Critical update", args[0])

    def test_browser_handoff_section_opens_and_copies_extension_folder(self):
        import tempfile
        from pathlib import Path

        nav = self.navigation
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "extension"
            folder.mkdir()
            with patch("app.update_navigation.extension_folder_path", return_value=folder), \
                    patch("app.update_navigation.os.startfile") as startfile:
                nav.browser_open_folder_button.invoke()
                startfile.assert_called_once_with(str(folder))
                self.assertIn("Opened", nav.browser_feedback.cget("text"))

                nav.browser_copy_folder_button.invoke()
                self.assertEqual(nav.clipboard_get(), str(folder))
                self.assertIn("Copied", nav.browser_feedback.cget("text"))

        with patch("app.update_navigation.webbrowser.open") as open_web:
            nav.browser_guide_button.invoke()
            open_web.assert_called_once_with(
                "https://github.com/parm2006/Conduit/blob/main/docs/chrome-handoff.md"
            )


class MainWindowUpdateNavigationTests(unittest.TestCase):
    @patch('app.update_panel.check_for_updates', return_value=None)
    def test_real_window_preserves_role_session_and_remote_mode(self, check):
        from app.gui import ConduitGUI
        with patch('app.gui.GlobalHotkeyMonitor.start'), \
                patch('app.gui.ConduitGUI._refresh_firewall_status'), \
                patch('app.update_panel.can_install', return_value=False):
            window = ConduitGUI()
        window.withdraw()
        try:
            self.assertEqual(set(window.tabview._tab_dict), {'Server (Host)', 'Client'})
            server, client = object(), object()
            window.server, window.client = server, client
            window.remote_mode_var.set(True)
            for role in ('Server (Host)', 'Client'):
                window.tabview.set(role)
                window.update_navigation.show()
                self.assertFalse(window.status_text.grid_info())
                window.update_navigation.hide()
                self.assertTrue(window.status_text.grid_info())
                self.assertEqual(window.tabview.get(), role)
                self.assertIs(window.server, server)
                self.assertIs(window.client, client)
                self.assertTrue(window.remote_mode_var.get())
            self.assertIs(window.update_panel, window.update_navigation.panel)
            # Let CTkTabview finish its delayed cleanup between role changes.
            window.update()
            time.sleep(.15)
            window.update()
            window.tabview.set('Server (Host)')
            window.deiconify()
            window.update()
            self.assertTrue(window.remote_mode_toggle.winfo_ismapped())
            toggle = window.remote_mode_toggle
            self.assertLessEqual(toggle.winfo_y() + toggle.winfo_height(), window.tab_server.winfo_height())
        finally:
            for token in window.tk.call('after', 'info'):
                window.tk.call('after', 'cancel', token)
            window.destroy()
