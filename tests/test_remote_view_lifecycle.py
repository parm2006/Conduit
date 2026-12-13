import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from app.client import ConduitClient
from app.display_topology import NativeRect


class RemoteViewLifecycleTests(unittest.TestCase):
    def test_visible_viewer_refreshes_entry_after_remote_to_remote_handoff(self):
        from app.input_router import RemoteClient
        from app.remote_view import RemoteView

        state = RemoteClient('session', 'client', 'second-display', (3, 200), 'new')
        view = RemoteView.__new__(RemoteView)
        view.server = SimpleNamespace(active_topology=None,
                                      input_router=SimpleNamespace(state=state))
        view.gui = SimpleNamespace(overlay_active=True, _remote_overlay_handoff='old',
                                   show_overlay=Mock())
        view.receiver = SimpleNamespace(stalled=lambda: False, native_picture_ready=lambda _: True,
                                        show_client_cursor=False)
        view._native_visible = True
        view._pointer_style = 'arrow'
        view.canvas = Mock()
        view.native_surface = Mock()
        view.map_window = Mock()
        view._returning = False
        view._shown_selection = None
        with patch('win32gui.GetCursorPos', return_value=(3, 200)):
            view._update()
        view.gui.show_overlay.assert_called_once_with()

    def test_accepted_primary_change_updates_viewer_and_input_scale(self):
        from app.gui import ConduitGUI
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.remote_view = Mock()
        gui.server = SimpleNamespace(input_router=SimpleNamespace(remote_viewport=(1920, 1080)))
        primary = NativeRect(0, 0, 2560, 1440)
        candidate = SimpleNamespace(server_id='server', machines=(SimpleNamespace(group=SimpleNamespace(
            machine_id='server', displays=(SimpleNamespace(enabled=True, primary=True, rect=primary),))),))
        self.assertTrue(hasattr(ConduitGUI, '_sync_remote_primary'))
        gui._sync_remote_primary(candidate)
        self.assertEqual(gui.server.remote_viewport, (2560, 1440))
        self.assertEqual(gui.server.input_router.remote_viewport, (2560, 1440))
        gui.remote_view.set_primary.assert_called_once_with(primary)

    def test_upscaled_view_preserves_fractional_mouse_motion(self):
        client = ConduitClient.__new__(ConduitClient)
        moves = []
        client.is_active = True
        client.speed_scale_x = client.speed_scale_y = .5
        client._remote_control_rect = NativeRect(0, 0, 100, 100)
        client.input_handler = SimpleNamespace(mouse=SimpleNamespace(position=(40, 40)),
                                               inject_move=lambda dx, dy: moves.append((dx, dy)))
        client.on_mouse_move({'dx': 1, 'dy': 0})
        client.on_mouse_move({'dx': 1, 'dy': 0})
        self.assertEqual(sum(int(dx) for dx, _dy in moves), 1)

    def test_client_remote_movement_clamps_to_logical_edge_before_handoff(self):
        client = ConduitClient.__new__(ConduitClient)
        moves = []
        client.is_active = True
        client.speed_scale_x = client.speed_scale_y = 1
        client._remote_control_rect = NativeRect(0, 0, 100, 100)
        client.input_handler = SimpleNamespace(mouse=SimpleNamespace(position=(98, 40)),
                                               inject_move=lambda dx, dy: moves.append((dx, dy)))
        client.on_mouse_move({'dx': 30, 'dy': 0})
        self.assertEqual(moves, [(1, 0)])

    def test_client_on_mouse_position_clamps_and_injects(self):
        client = ConduitClient.__new__(ConduitClient)
        positions = []
        edge_checks = []
        client.is_active = True
        client._remote_control_rect = NativeRect(0, 0, 1920, 1080)
        client.input_handler = SimpleNamespace(
            inject_position=lambda x, y: positions.append((x, y)),
            check_edge_hit=lambda x, y: edge_checks.append((x, y)),
        )
        self.assertTrue(client.on_mouse_position({'x': 500, 'y': 300}))
        self.assertEqual(positions, [(500, 300)])
        self.assertEqual(edge_checks, [(500, 300)])

        # Test out-of-bounds clamping
        self.assertTrue(client.on_mouse_position({'x': 2500, 'y': -50}))
        self.assertEqual(positions[-1], (1919, 0))
        self.assertEqual(edge_checks[-1], (1919, 0))

    def test_client_cursor_hides_only_viewer_pointer_until_return(self):
        from app.remote_view import RemoteView
        view = RemoteView.__new__(RemoteView)
        view.gui = SimpleNamespace(overlay=Mock())
        view.canvas = Mock()
        view._pointer_style = None
        view._set_pointer(True)
        view._set_pointer(True)
        view.canvas.config.assert_called_once_with(cursor='none')
        view.gui.overlay.config.assert_called_once_with(cursor='none')
        view._set_pointer(False)
        view.canvas.config.assert_called_with(cursor='arrow')
        view.gui.overlay.config.assert_called_with(cursor='arrow')

    def test_fallback_is_on_a_distinct_visible_window_after_native(self):
        import tkinter as tk
        from PIL import Image
        from app.input_router import RemoteClient
        from app.remote_view import RemoteView
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.geometry('320x200')
        view = RemoteView.__new__(RemoteView)
        view.canvas = tk.Canvas(root, bg='black')
        view.canvas.pack(fill='both', expand=True)
        view.native_surface = tk.Frame(root, bg='black')
        view.native_surface.place(x=0, y=0, relwidth=1, relheight=1)
        view._native_visible = True
        view._returning = False
        view._pointer_style = None
        view._cursor = None
        view.map_window = Mock()
        view.primary = NativeRect(0, 0, 320, 200)
        view.gui = SimpleNamespace(overlay=root, overlay_active=True, _remote_overlay_handoff='after-reload')
        remote = RemoteClient('session', 'client', 'display', (2, 3), 'after-reload')
        view._shown_selection = remote
        view.server = SimpleNamespace(input_router=SimpleNamespace(state=remote))
        view.receiver = Mock(show_client_cursor=False)
        view.receiver.stalled.return_value = False
        view.receiver.native_picture_ready.return_value = False
        view.receiver.take_frame.return_value = (remote, Image.new('RGB', (320, 200), 'red'), (0, 0), None)
        root.update()
        view._update()
        root.update()
        import sys
        self.assertTrue(view.canvas.find_withtag('video'))
        self.assertNotEqual(view.canvas.winfo_id(), view.native_surface.winfo_id())
        if sys.platform == 'win32':
            import win32gui
            self.assertEqual(
                win32gui.ChildWindowFromPoint(root.winfo_id(), (40, 40)),
                view.canvas.winfo_id(),
            )
            view.receiver.native_picture_ready.return_value = True
            view._update()
            root.update()
            self.assertEqual(
                win32gui.ChildWindowFromPoint(root.winfo_id(), (40, 40)),
                view.native_surface.winfo_id(),
            )
        else:
            x, y = root.winfo_rootx()+40, root.winfo_rooty()+40
            self.assertIs(root.winfo_containing(x, y), view.canvas)
            view.receiver.native_picture_ready.return_value = True
            view._update()
            root.update()
            self.assertIs(root.winfo_containing(x, y), view.native_surface)

    def test_remote_view_has_explicit_close(self):
        self.assertIsNotNone(importlib.util.find_spec('app.remote_view'))
        from app.remote_view import RemoteView
        view = RemoteView.__new__(RemoteView)
        view.gui = SimpleNamespace(after_cancel=Mock(), overlay=Mock())
        view.receiver = Mock()
        view.map_window = Mock()
        view.canvas = Mock()
        view._timer = 'tick'
        view.close()
        view.receiver.stop.assert_called_once()
        view.map_window.close.assert_called_once()
        view.gui.after_cancel.assert_called_once_with('tick')
