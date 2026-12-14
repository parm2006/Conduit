import unittest
from unittest.mock import Mock, patch

import customtkinter as ctk

from app.keyboard_navigation import _control, install_keyboard_navigation


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        self.root = ctk.CTk()
        self.addCleanup(self._close)
        install_keyboard_navigation(self.root)
        self.root.geometry('400x600')
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args[1])

    def _close(self):
        for token in self.root.tk.call('after', 'info'):
            self.root.tk.call('after', 'cancel', token)
        self.root.destroy()

    def key(self, sequence):
        self.root.update()
        (self.root.focus_get() or self.root).event_generate(sequence)
        self.root.update()
        if self.errors:
            raise self.errors[0]
        return _control(self.root.focus_get())

    def test_fields_buttons_toggle_and_layout_changes(self):
        entry = ctk.CTkEntry(self.root)
        entry.pack()
        command = Mock()
        button = ctk.CTkButton(self.root, text='Connect', command=command)
        button.pack()
        ctk.CTkButton(self.root, state='disabled').pack()
        toggle = ctk.CTkSwitch(self.root, text='Remote mode')
        toggle.pack()
        chooser = ctk.CTkOptionMenu(self.root, values=['Always', 'Wi-Fi'])
        chooser.pack()
        self.root.update()
        self.root.focus_force()
        self.assertIs(self.key('<Tab>'), entry)
        self.key('<space>')
        self.assertEqual(entry.get(), ' ')
        self.assertIs(self.key('<Tab>'), button)
        self.key('<Return>')
        command.assert_called_once()
        self.key('<space>')
        self.assertEqual(command.call_count, 2)
        self.assertIs(self.key('<Tab>'), toggle)
        self.key('<space>')
        self.assertTrue(toggle.get())
        self.assertIs(self.key('<Tab>'), chooser)
        with patch.object(chooser, '_open_dropdown_menu') as show:
            self.key('<Return>')
            show.assert_called_once()
        self.assertIs(self.key('<Shift-Tab>'), toggle)
        button.pack_forget()
        self.assertIs(self.key('<Shift-Tab>'), entry)

    def test_roles_and_segmented_options(self):
        tabs = ctk.CTkTabview(self.root)
        tabs.pack()
        tabs.add('Server')
        tabs.add('Client')
        ctk.CTkButton(tabs.tab('Server'), text='Hidden').pack()
        ip = ctk.CTkComboBox(tabs.tab('Client'), values=['localhost'])
        ip.pack()
        options = ctk.CTkSegmentedButton(tabs.tab('Client'), values=['One', 'Two'])
        options.pack()
        self.root.update()
        self.root.focus_force()
        self.assertEqual(self.key('<Tab>').cget('text'), 'Server')
        self.assertEqual(self.key('<Tab>').cget('text'), 'Client')
        self.key('<Return>')
        self.assertEqual(tabs.get(), 'Client')
        self.assertIs(self.key('<Tab>'), ip)
        with patch.object(ip, '_open_dropdown_menu') as show:
            self.key('<Down>')
            show.assert_called_once()
        self.assertEqual(self.key('<Tab>').cget('text'), 'One')
        self.key('<space>')
        self.assertEqual(options.get(), 'One')

    def test_numlock_and_capslock_do_not_block_tab_or_button_activation(self):
        entry = ctk.CTkEntry(self.root)
        entry.pack()
        clicked = Mock()
        button = ctk.CTkButton(self.root, text='Connect', command=clicked)
        button.pack()
        status_box = ctk.CTkTextbox(self.root, height=60)
        status_box.pack()
        self.root.update()
        self.root.focus_force()
        entry._entry.focus_set()
        self.root.update()

        # On Windows Tk, 0x08 is NumLock and 0x02 is CapsLock; Tab/Return/Space must still work.
        self.root.focus_get().event_generate('<Tab>', state=0x08)
        self.root.update()
        self.assertIs(_control(self.root.focus_get()), button)

        self.root.focus_get().event_generate('<Return>', state=0x0A)
        self.root.update()
        clicked.assert_called_once()

        # Pressing Tab again wraps to entry and never visits the status textbox.
        self.root.focus_get().event_generate('<Tab>', state=0x08)
        self.root.update()
        self.assertIs(_control(self.root.focus_get()), entry)

        # Control+Tab (0x04) and Windows Alt+Tab (0x20000) are not hijacked by our traverse().
        status_box._textbox.configure(takefocus=False)
        self.root.focus_get().event_generate('<Tab>', state=0x04)
        self.root.update()
        self.assertIsNot(_control(self.root.focus_get()), button)

        entry._entry.focus_set()
        self.root.update()
        if self.root.tk.call('tk', 'windowingsystem') == 'win32':
            self.root.focus_get().event_generate('<Tab>', state=0x20000)
            self.root.update()
            self.assertIsNot(_control(self.root.focus_get()), button)


class MainKeyboardTests(unittest.TestCase):
    @patch('app.update_panel.check_for_updates', return_value=None)
    @patch('app.gui.GlobalHotkeyMonitor.start')
    @patch('app.gui.ConduitGUI._refresh_firewall_status')
    def test_real_client_actions_and_settings(self, *_):
        from app.gui import ConduitGUI
        root = ConduitGUI()
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args[1])

        def press(key):
            root.update()
            (root.focus_get() or root).event_generate(key)
            root.update()
            if errors:
                raise errors[0]
            return _control(root.focus_get())

        try:
            root.update()
            root.after(150, root.quit)
            root.mainloop()
            root.tabview.set('Client')
            root.update()
            root.focus_force()
            root.client_ip_entry._entry.focus_set()
            self.assertIs(press('<Tab>'), root.client_port_entry)
            self.assertIs(press('<Tab>'), root.client_password_entry)
            self.assertIs(press('<Tab>'), root.client_connect_btn)
            self.assertIs(press('<Tab>'), root.repair_btn)
            nav = root.update_navigation
            self.assertIs(press('<Tab>'), nav.button)
            self.assertIs(press('<Return>'), nav.back)
            nav.categories['Remote video']._canvas.focus_set()
            self.assertIs(press('<space>'), nav.back)
            self.assertIs(nav.active, nav.sections['Remote video'])
            save = press('<Shift-Tab>')
            self.assertEqual(save.cget('text'), 'Save')
            self.assertIs(press('<Tab>'), nav.back)
            press('<Return>')
            self.assertIsNone(nav.active)
            press('<space>')
            root.client_connect_btn.pack_forget()
            root.client_disconnect_btn.pack(pady=10)
            root.client_password_entry._entry.focus_set()
            self.assertIn(root.client_disconnect_btn, [press('<Tab>') for _ in range(3)])

            # Server (Host) tab (idle + connected client) must traverse every control without error,
            # including with Windows NumLock (0x08) active, and never land on status_text.
            from app.display_topology import Display, MachineDisplayGroup, NativeRect
            from app.keyboard_navigation import _visible_controls, _visual_order

            root.tabview.set('Server (Host)')
            root.update()
            root.firewall_action_btn.pack(side='right', padx=(8, 0))
            client_group = MachineDisplayGroup(
                'client-kbd-1',
                'Laptop',
                (Display('disp-1', NativeRect(0, 0, 1920, 1080), 96, 0, True),),
            )
            root.topology_editor.state.add_client(client_group)
            root.topology_editor.state.move_machine('client-kbd-1', -1, 0)
            root.topology_editor._render()
            root.update()
            root.focus_set()
            root.update()
            expected_server = _visual_order(_visible_controls(root))
            visited_server = []
            for _ in range(len(expected_server)):
                (root.focus_get() or root).event_generate('<Tab>', state=0x08)
                root.update()
                if errors:
                    raise errors[0]
                self.assertIsNot(root.focus_get(), root.status_text._textbox)
                visited_server.append(_control(root.focus_get()))
            self.assertEqual(visited_server, expected_server)
            self.assertIn(root.server_port_entry, visited_server)
            self.assertIn(root.server_password_entry, visited_server)
            self.assertIn(root.firewall_action_btn, visited_server)
            self.assertIn(root.topology_editor.canvas, visited_server)
            self.assertIn(root.server_start_btn, visited_server)
            self.assertIn(root.remote_mode_toggle, visited_server)
            self.assertIn(nav.button, visited_server)

            # Startup section row order must put Open on startup before its OptionMenu.
            nav.show()
            nav.open_section('Startup')
            sp = nav.sections['Startup']
            sp.enabled.set(True)
            sp.choice.set('Specific networks only')
            sp.names = ['HomeWiFi']
            sp.save.configure(state='normal')
            sp.refresh()
            root.update()
            startup_controls = _visual_order(_visible_controls(root))
            self.assertEqual(startup_controls[0].cget('text'), 'Open on startup')
            self.assertIs(startup_controls[1], sp.choice)
            self.assertIn(sp.entry, startup_controls)
            self.assertIn(sp.current, startup_controls)
            self.assertIn(sp.save, startup_controls)
            self.assertIs(startup_controls[-1], nav.back)
        finally:
            for token in root.tk.call('after', 'info'):
                root.tk.call('after', 'cancel', token)
            root.destroy()
