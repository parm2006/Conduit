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

    def test_network_unregister_callback_and_video_receiver_stop_prevents_duplicates(self):
        from app.network import NetworkClient, NetworkServer
        from app.remote_video import ServerVideoReceiver

        srv_ctrl = NetworkServer('secret', role='control')
        srv_data = NetworkServer('secret', role='data')
        cli = NetworkClient('secret', role='data')

        cb = lambda _msg: None
        srv_ctrl.register_callback('stream_started', cb)
        cli.register_callback('remote_video_frame', cb)
        self.assertTrue(srv_ctrl.unregister_callback('stream_started', cb))
        self.assertFalse(srv_ctrl.unregister_callback('stream_started', cb))
        self.assertTrue(cli.unregister_callback('remote_video_frame', cb))
        self.assertFalse(cli.unregister_callback('remote_video_frame', cb))

        receiver = ServerVideoReceiver.__new__(ServerVideoReceiver)
        receiver.server = SimpleNamespace(control_network=srv_ctrl, data_network=srv_data)
        receiver._stop = Mock()
        receiver._wake = Mock()
        receiver._lock = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        srv_data.register_callback('remote_video_frame', receiver.receive)
        srv_ctrl.register_callback('stream_started', receiver._on_stream_started)

        receiver.stop()
        self.assertEqual(srv_data.callbacks.get('remote_video_frame'), [])
        self.assertEqual(srv_ctrl.callbacks.get('stream_started'), [])

    def test_server_set_remote_viewport_updates_live_topology_and_returns_cursor(self):
        from app.display_topology import Display, DraftTopology, MachineDisplayGroup, PlacedMachine
        from app.server import ConduitServer

        srv_group = MachineDisplayGroup('server', 'Server', (
            Display('s', NativeRect(0, 0, 100, 100), 100, 0, True),
        ))
        cli_group = MachineDisplayGroup('client', 'Client', (
            Display('c', NativeRect(0, 0, 100, 100), 100, 0, True),
            Display('c2', NativeRect(100, 0, 200, 100), 100, 0, False),
        ))
        topology = (
            DraftTopology('server', (PlacedMachine(srv_group, 0, 0), PlacedMachine(cli_group, 1, 0)))
            .validate().validated.activate(7)
        )

        server = ConduitServer.__new__(ConduitServer)
        server.input_handler = Mock()
        server.session_registry = SimpleNamespace(active_sessions=lambda: ())
        server.pressed_keys = set()
        server.on_capture_stop = None
        server.routing_suspended = False
        server.control_connected = True
        server.active_topology = topology
        server.input_router = None
        server.remote_viewport = None
        returned = []
        active_remote = [True]
        server._remote_destination_active = lambda: active_remote[0]
        server._return_cursor_to_server = lambda: (active_remote.__setitem__(0, False), returned.append(True))

        self.assertTrue(server.set_remote_viewport((100, 100)))
        self.assertEqual(returned, [True])
        self.assertEqual(server.remote_viewport, (100, 100))
        self.assertEqual(server.input_router.topology.version, 7)
        self.assertEqual(server.input_router.remote_viewport, (100, 100))
        self.assertEqual(
            server.input_router.topology.resolve_edge('client', 'c', 'right', 0.5).mapping.destination_display_id,
            'c2',
        )

        self.assertTrue(server.set_remote_viewport(None))
        self.assertIsNone(server.remote_viewport)
        self.assertEqual(server.input_router.topology.version, 7)
        self.assertIsNone(server.input_router.remote_viewport)
        with self.assertRaises(KeyError):
            server.input_router.topology.resolve_edge('client', 'c', 'right', 0.5)

    def test_gui_remote_mode_live_toggle_lifecycle_and_rollback(self):
        from app.error_codes import REMOTE_VIEW_START_FAILED
        from app.gui import ConduitGUI

        class Var:
            def __init__(self, value=False):
                self.value = value
            def get(self):
                return self.value
            def set(self, value):
                self.value = bool(value)

        primary = NativeRect(0, 0, 1920, 1080)
        topology = SimpleNamespace(
            server_id='server',
            machines=(SimpleNamespace(group=SimpleNamespace(
                machine_id='server',
                displays=(SimpleNamespace(enabled=True, primary=True, rect=primary),),
            )),),
        )

        gui = ConduitGUI.__new__(ConduitGUI)
        gui.remote_mode_var = Var(True)
        gui.remote_view = None
        gui.overlay = None
        gui.overlay_active = False
        gui.server = None
        gui._init_overlay = Mock(side_effect=lambda: setattr(gui, 'overlay', Mock(winfo_exists=lambda: True)))
        gui.stop_server = Mock()
        gui._set_status = Mock()

        # Server not running -> no-op, selection stays for next Start Server
        gui._on_remote_mode_toggled()
        self.assertIsNone(gui.remote_view)
        gui._init_overlay.assert_not_called()

        # Live toggle OFF -> ON while Server is running
        gui.server = SimpleNamespace(
            _running=True,
            active_topology=topology,
            set_remote_viewport=Mock(return_value=True),
        )
        fake_view = SimpleNamespace(viewport=(1920, 1080), close=Mock())
        with patch('app.remote_view.RemoteView', return_value=fake_view) as rv_cls:
            gui._on_remote_mode_toggled()
        rv_cls.assert_called_once_with(gui, gui.server, primary)
        self.assertIs(gui.remote_view, fake_view)
        gui.server.set_remote_viewport.assert_called_once_with((1920, 1080))

        # Live toggle ON -> OFF while Server is running recreates clean standard overlay
        gui.server.set_remote_viewport.reset_mock()
        gui._init_overlay.reset_mock()
        first_overlay = gui.overlay
        gui.remote_mode_var.set(False)
        gui._on_remote_mode_toggled()
        gui.server.set_remote_viewport.assert_called_once_with(None)
        fake_view.close.assert_called_once()
        first_overlay.destroy.assert_called_once()
        gui._init_overlay.assert_called_once()
        self.assertIsNone(gui.remote_view)

        # Rollback when RemoteView fails during live toggle keeps Server running
        gui.server.set_remote_viewport.reset_mock()
        gui._init_overlay.reset_mock()
        gui.remote_mode_var.set(True)
        with patch('app.remote_view.RemoteView', side_effect=RuntimeError('dxgi unavailable')):
            gui._on_remote_mode_toggled()
        self.assertFalse(gui.remote_mode_var.get())
        self.assertIsNone(gui.remote_view)
        gui.server.set_remote_viewport.assert_called_once_with(None)
        gui.stop_server.assert_not_called()
        gui._init_overlay.assert_called_once()
        self.assertEqual(gui._set_status.call_args.kwargs['error_code'], REMOTE_VIEW_START_FAILED)
        self.assertEqual(gui._set_status.call_args.args[1], 'orange')

    def test_remote_view_native_surface_configure_and_show_overlay_resize(self):
        from app.gui import ConduitGUI
        from app.input_router import RemoteClient
        from app.remote_view import RemoteView

        bound = {}
        frame_inst = Mock(winfo_id=lambda: 99)
        frame_inst.bind.side_effect = lambda event, fn: bound.setdefault(event, fn)
        receiver_inst = Mock()
        primary = NativeRect(0, 0, 1920, 1080)
        overlay = Mock(winfo_exists=lambda: True)
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.overlay = overlay
        gui.after = Mock()
        gui.overlay_center_x = 0
        gui.overlay_center_y = 0

        with patch('app.remote_view.WindowsMapOverlay'), patch(
                'app.remote_view.tk.Canvas', return_value=Mock()), patch(
                'app.remote_view.tk.Frame', return_value=frame_inst), patch(
                'app.input_geometry.set_physical_toplevel_rect'), patch(
                'app.remote_view.ServerVideoReceiver', return_value=receiver_inst):
            view = RemoteView(gui, SimpleNamespace(active_topology=None), primary)

        self.assertIn('<Configure>', bound)
        bound['<Configure>'](SimpleNamespace(width=1, height=1))
        receiver_inst.resize.assert_not_called()
        bound['<Configure>'](SimpleNamespace(width=1920, height=1080))
        receiver_inst.resize.assert_called_once_with(1920, 1080)

        receiver_inst.resize.reset_mock()
        state = RemoteClient('session', 'client', 'screen', (10, 20), 'h1')
        gui.server = SimpleNamespace(input_router=SimpleNamespace(state=state, topology=None))
        gui.remote_view = view
        gui.overlay_active = False
        gui.transfer_toast = Mock()
        gui._get_remote_geometry_and_projection = lambda: (None, None, None)
        gui._warp_remote_entry_cursor = Mock()
        gui.after = lambda _delay, fn: fn()

        with patch('app.input_geometry.set_physical_toplevel_rect'):
            gui.show_overlay()

        receiver_inst.resize.assert_called_once_with(1920, 1080)

    def test_transient_video_stall_does_not_kick_back_to_server_view(self):
        from app.input_router import RemoteClient
        from app.remote_view import RemoteView

        state = RemoteClient('session', 'client', 'display', (5, 5), 'h-stall')
        view = RemoteView.__new__(RemoteView)
        view.server = SimpleNamespace(active_topology=None,
                                      input_router=SimpleNamespace(state=state))
        view.gui = SimpleNamespace(overlay_active=True, _remote_overlay_handoff='h-stall',
                                   overlay=None, show_overlay=Mock())
        view.receiver = SimpleNamespace(stalled=lambda: True, native_picture_ready=lambda _: True,
                                        show_client_cursor=False)
        view._native_visible = True
        view._pointer_style = 'arrow'
        view.canvas = Mock()
        view.native_surface = Mock()
        view.map_window = Mock()
        view._returning = False
        view._shown_selection = state
        view._status_badge = None
        view._reconnecting = False
        view._restore_local = Mock()

        with patch('win32gui.GetCursorPos', return_value=(5, 5)):
            view._update()

        view._restore_local.assert_not_called()
        self.assertTrue(view._reconnecting)
        view.receiver = SimpleNamespace(stalled=lambda: False, native_picture_ready=lambda _: True,
                                        show_client_cursor=False)
        with patch('win32gui.GetCursorPos', return_value=(5, 5)):
            view._update()
        self.assertFalse(view._reconnecting)
