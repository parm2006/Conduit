import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import customtkinter as ctk

from app.configured_networks import (
    ConfiguredMember,
    ConfiguredNetwork,
    ConfiguredNetworkStore,
    generate_network_id,
    generate_network_key,
    generate_signing_keypair,
)
from app.configured_networks_panel import ConfiguredNetworksPanel
from app.display_topology import Display, DraftTopology, MachineDisplayGroup, NativeRect, PlacedMachine
from app.error_codes import OK
from app.gui import ConduitGUI
from app.remote_map import (
    LAYOUT_FLASH_DURATION_MS,
    layout_flash_position,
    parse_layout_flash_cells,
    render_layout_flash,
    serialize_layout_flash_cells,
)
from app.startup_panel import StartupPanel
from app.windows_map_overlay import LayoutFlashOverlay


class _MemoryProtector:
    def protect(self, data):
        return b"ENC:" + bytes(b ^ 0x42 for b in data)

    def unprotect(self, data):
        return bytes(b ^ 0x42 for b in data[4:])


class _FakeButton:
    def __init__(self, text=""):
        self.text = text
        self.state = "normal"
        self.packed = False

    def configure(self, **kwargs):
        if "text" in kwargs:
            self.text = kwargs["text"]
        if "state" in kwargs:
            self.state = kwargs["state"]

    def pack(self, **_kwargs):
        self.packed = True

    def pack_forget(self):
        self.packed = False


def _make_network(store, local_id="windows:srv", role="server"):
    _priv, pub = store.load_or_create_signing_key()
    peer_pub = generate_signing_keypair()[1]
    if role == "server":
        members = (
            ConfiguredMember(local_id, "MyPC", "server", pub, "aa" * 32),
            ConfiguredMember("windows:cli", "Laptop", "client", peer_pub, "bb" * 32),
        )
    else:
        members = (
            ConfiguredMember("windows:srv", "MyPC", "server", peer_pub, "aa" * 32),
            ConfiguredMember(local_id, "Laptop", "client", pub, "bb" * 32),
        )
    net = ConfiguredNetwork(
        network_id=generate_network_id(),
        name="Work Setup",
        network_key=generate_network_key(),
        port=28903,
        members=members,
    )
    return store.upsert_network(net)


class ConfiguredNetworksPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = ctk.CTk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        for token in cls.root.tk.call("after", "info"):
            cls.root.tk.call("after", "cancel", token)
        cls.root.destroy()

    def test_panel_lists_toggles_activates_and_removes_networks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            net = _make_network(store, local_id="windows:srv", role="server")
            activated = []
            panel = ConfiguredNetworksPanel(
                self.root,
                on_activate_network=activated.append,
                store_factory=lambda: store,
                local_machine_id_fn=lambda: "windows:srv",
            )
            panel.reload()
            self.assertEqual(len(panel._networks), 1)
            panel._toggle_auto(net.network_id, False)
            self.assertFalse(store.find_network(net.network_id).auto_connect)
            panel._activate(net)
            self.assertEqual(activated, [net])
            panel._remove_network(net.network_id)
            self.assertEqual(store.load_networks(), [])
            panel.destroy()

    def test_startup_panel_shows_configured_mode_without_wifi_widgets(self):
        panel = StartupPanel(self.root)
        with patch("app.startup_panel.installed_startup", return_value="configured"), \
                patch.object(StartupPanel, "_configured_network_count", return_value=2):
            panel.reload()
        self.assertTrue(panel.enabled.get())
        self.assertEqual(panel.choice.get(), "Configured networks only")
        self.assertIn("2 auto-connect networks", panel.note.cget("text"))
        self.assertFalse(hasattr(panel, "entry"))
        self.assertFalse(hasattr(panel, "current"))
        with patch("app.startup_panel.installed_startup", return_value=0) as installer:
            panel.submit()
            installer.assert_called_once_with("configured")
        panel.destroy()


class ConfiguredNetworksGuiTests(unittest.TestCase):
    def _bare_gui(self, store):
        gui = ConduitGUI.__new__(ConduitGUI)
        gui._cn_store = store
        gui._cn_presence_engine = None
        gui._cn_active_network_id = None
        gui._cn_pending_topology = None
        gui._cn_auto_applying = False
        gui._cn_configure_in_progress = False
        gui._cn_auto_connect_target = None
        gui._cn_auto_connect_timer = None
        gui._cn_init_timer = None
        gui._role_swap_in_progress = False
        gui._close_started = False
        gui.server = None
        gui.client = None
        gui.server_configure_btn = _FakeButton()
        gui.client_configure_btn = _FakeButton()
        gui.server_stop_btn = _FakeButton()
        gui.server_start_btn = _FakeButton()
        gui.server_swap_btn = _FakeButton()
        gui.client_connect_btn = _FakeButton()
        gui.client_disconnect_btn = _FakeButton()
        gui.client_swap_btn = _FakeButton()
        gui.after = lambda _delay, cb: cb() or "t"
        gui.after_cancel = lambda _t: None
        gui.ensure_visible = lambda: None
        gui._hide_connection_toasts = lambda: None
        gui._stop_server_display_monitor = lambda: None
        gui._close_remote_view = lambda **_kw: None
        gui.statuses = []
        gui._set_status = lambda msg, color="gray", error_code="XX", **_kw: gui.statuses.append((msg, color, error_code))
        return gui

    def test_configure_button_visibility_and_label_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            gui = self._bare_gui(store)
            with patch("app.gui.windows_machine_id", return_value="windows:srv"):
                # Idle -> hidden
                gui._update_configure_buttons()
                self.assertFalse(gui.server_configure_btn.packed)
                self.assertFalse(gui.client_configure_btn.packed)

                # Connected server, not yet enrolled -> "Configure Network"
                gui.server = SimpleNamespace(
                    control_network=SimpleNamespace(port=28903),
                    session_registry=SimpleNamespace(ready_sessions=lambda: [SimpleNamespace(peer_identity="windows:cli")]),
                )
                gui._update_configure_buttons()
                self.assertTrue(gui.server_configure_btn.packed)
                self.assertEqual(gui.server_configure_btn.text, "Configure Network")

                # Once enrolled -> "Configured" (disabled)
                _make_network(store, local_id="windows:srv", role="server")
                gui._update_configure_buttons()
                self.assertEqual(gui.server_configure_btn.text, "✓ Configured")
                self.assertEqual(gui.server_configure_btn.state, "disabled")

    def test_enrollment_completion_auto_enables_configured_startup_and_applies_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            net = _make_network(store, local_id="windows:srv", role="server")
            srv_g = MachineDisplayGroup("windows:srv", "MyPC", (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            cli_g = MachineDisplayGroup("windows:cli", "Laptop", (Display("d2", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            draft = DraftTopology(
                server_id="windows:srv",
                machines=(PlacedMachine(srv_g, 0, 0), PlacedMachine(cli_g, 1, 0)),
            )
            applied = []
            gui = self._bare_gui(store)
            gui.topology_editor = SimpleNamespace(
                state=SimpleNamespace(draft=draft, active=None, has_unapplied_changes=True),
                apply_current_draft=lambda: applied.append(gui._cn_auto_applying),
            )
            gui.server = SimpleNamespace(
                control_network=SimpleNamespace(port=28903),
                session_registry=SimpleNamespace(ready_sessions=lambda: [SimpleNamespace(peer_identity="windows:cli")]),
            )
            startup_mock = Mock(side_effect=["manual", 0])
            with patch("app.gui.installed_startup", startup_mock, create=True), \
                    patch("app.gui.windows_machine_id", return_value="windows:srv"):
                gui._on_server_configured_network_complete(gui.server, True, net, None)
            self.assertEqual(gui._cn_active_network_id, net.network_id)
            self.assertEqual(startup_mock.call_args_list[0].args, ("read",))
            self.assertEqual(startup_mock.call_args_list[1].args, ("configured",))
            self.assertEqual(applied, [True])
            self.assertEqual(gui.statuses[-1][1], "green")
            self.assertEqual(gui.statuses[-1][2], OK)

            gui._ensure_background_watcher = Mock()
            with patch("app.gui.installed_startup", return_value="configured", create=True):
                gui._auto_enable_configured_startup()
            gui._ensure_background_watcher.assert_called_once_with()

    def test_init_consumes_autostart_trigger_before_idle_presence(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            net = _make_network(store, local_id="windows:cli", role="client")
            store.write_autostart_trigger(
                network_id=net.network_id, role="client", port=28903, peer_ip="192.168.1.44"
            )
            gui = self._bare_gui(store)
            gui._start_configured_network_client = Mock()
            gui._start_idle_cn_presence = Mock()
            gui._init_configured_networks()
            gui._start_configured_network_client.assert_called_once_with(
                net, peer_ip="192.168.1.44", auto_background=True
            )
            gui._start_idle_cn_presence.assert_not_called()

    def test_manual_stop_and_disconnect_keep_presence_listening_without_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            net = _make_network(store, local_id="windows:srv", role="server")
            gui = self._bare_gui(store)
            gui._cn_active_network_id = net.network_id
            gui._start_idle_cn_presence = Mock()
            gui.stop_server()
            self.assertTrue(store.is_manually_disconnected(net.network_id))
            gui._start_idle_cn_presence.assert_called_once_with(
                send_initial_burst=False,
                reason="manual_stop",
            )

            # Starting server manually clears manual disconnect marker.
            gui._stop_idle_cn_presence = Mock()
            gui._start_server_after_firewall = Mock()
            gui._start_configured_network_server(net)
            self.assertFalse(store.is_manually_disconnected(net.network_id))

            gui._start_idle_cn_presence.reset_mock()
            gui._cn_active_network_id = net.network_id
            gui._cancel_client_auto_reconnect = lambda: None
            gui._set_client_resolved_ip_hint = lambda _h: None
            gui._selected_saved_server_mac_hint = lambda: ""
            gui._update_swap_buttons = lambda: None
            gui.disconnect_client()
            self.assertTrue(store.is_manually_disconnected(net.network_id))
            gui._start_idle_cn_presence.assert_called_once_with(
                send_initial_burst=False,
                reason="manual_disconnect",
            )

            # Starting client manually clears manual disconnect marker.
            gui._attempt_cn_auto_connect = Mock()
            gui._start_configured_network_client(net, peer_ip=None)
            self.assertFalse(store.is_manually_disconnected(net.network_id))

            # Peer-initiated disconnect (Server stopping) must NOT mark manual disconnect
            # AND must restart passive presence listening on the Client GUI.
            gui._start_idle_cn_presence.reset_mock()
            fake_client = SimpleNamespace(control_connected=False, disconnect=Mock(), configured_network=net)
            gui.client = fake_client
            gui._cn_active_network_id = net.network_id
            gui.disconnect_client(target_client=fake_client)
            self.assertFalse(store.is_manually_disconnected(net.network_id))
            gui._start_idle_cn_presence.assert_called_once_with(
                send_initial_burst=False,
                reason="peer_disconnected",
            )

    def test_cn_auto_reconnect_uses_cn_discovery_and_transitions_to_passive_listener(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            net = _make_network(store, local_id="windows:cli", role="client")
            gui = self._bare_gui(store)
            gui._client_auto_reconnect_timer = None
            gui._client_auto_reconnecting = True
            gui._client_auto_reconnect_attempt = 0
            gui._client_auto_reconnect_target = {
                "configured_network_id": net.network_id,
                "name": "Pair Name",
                "port": net.port,
            }
            captured = []
            gui._start_client_connection = lambda **kw: captured.append(kw)
            gui._attempt_client_auto_reconnect()
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["configured_network"], net)
            self.assertIsNotNone(captured[0]["saved_record"])
            self.assertEqual(captured[0]["saved_record"]["machine_id"], "windows:srv")
            self.assertTrue(captured[0]["auto_reconnect"])

            # Verify _start_client_connection runs discover_configured_network_server when direct_ip is None.
            gui2 = self._bare_gui(store)
            gui2._set_client_resolved_ip_hint = Mock()
            gui2._on_transfer_status = Mock()
            gui2._approve_fingerprint = Mock()
            gui2._on_emergency_exit_global = Mock()
            gui2._on_client_disconnected_event = Mock()
            gui2._on_remote_daemon_mode = Mock()
            gui2._on_disconnect_notice = Mock()
            gui2._on_remote_reload_connection = Mock()
            gui2._on_remote_app_shutdown = Mock()
            gui2._on_topology_identify = Mock()
            gui2._on_candidate_pending_toast = Mock()
            gui2._hide_topology_toast = Mock()
            gui2._on_client_topology_applied = Mock()
            gui2._update_swap_buttons = Mock()
            gui2.winfo_screenwidth = lambda: 1920
            gui2.winfo_screenheight = lambda: 1080
            gui2._client_auto_reconnect_attempt = 0
            connect_calls = []

            class _FakeClient:
                def __init__(self, **_kw):
                    self.control_network = SimpleNamespace(register_callback=lambda *_a: None, last_error=None)

                def set_screen_size(self, _w, _h):
                    return None

                def connect(self, ip, port, cb):
                    connect_calls.append((ip, port))
                    cb(True, None)

                def disconnect(self):
                    return None

            discover_mock = Mock(return_value=("192.168.1.77", True))
            legacy_resolve_mock = Mock(return_value=(None, None))
            done_threads = []

            class _SyncThread:
                def __init__(self, target, **_kw):
                    self._target = target

                def start(self):
                    self._target()
                    done_threads.append(True)

            with patch("app.gui._resolve", side_effect=lambda name: {
                "ConduitClient": _FakeClient,
                "discover_configured_network_server": discover_mock,
                "resolve_saved_machine_ip": legacy_resolve_mock,
            }[name]), patch("app.gui.windows_machine_id", return_value="windows:cli"), \
                    patch("app.gui.threading.Thread", _SyncThread):
                gui2._handle_connect_result = Mock()
                gui2._start_client_connection(
                    target_text="MyPC",
                    port=net.port,
                    password="",
                    saved_record=captured[0]["saved_record"],
                    configured_network=net,
                    auto_reconnect=True,
                )
            self.assertEqual(done_threads, [True])
            discover_mock.assert_called_once_with(store, net, "windows:cli")
            legacy_resolve_mock.assert_not_called()
            self.assertEqual(connect_calls, [("192.168.1.77", net.port)])

            # After 6 failed active attempts on a CN target, switch to passive listening.
            gui._start_idle_cn_presence = Mock()
            gui._update_swap_buttons = Mock()
            gui._client_auto_reconnecting = True
            gui._client_auto_reconnect_attempt = 6
            gui._client_auto_reconnect_target = {
                "configured_network_id": net.network_id,
                "name": "MyPC",
                "port": net.port,
            }
            gui._cn_active_network_id = net.network_id
            gui._cn_auto_connecting = True
            failing_client = SimpleNamespace(
                control_network=SimpleNamespace(last_error=TimeoutError("dropped")),
                disconnect=Mock(),
            )
            gui.client = failing_client
            gui._handle_connect_result(failing_client, False, "timed out", "MyPC", net.port)
            self.assertFalse(gui._client_auto_reconnecting)
            self.assertIsNone(gui._cn_active_network_id)
            self.assertFalse(gui._cn_auto_connecting)
            gui._start_idle_cn_presence.assert_called_once_with(
                send_initial_burst=False,
                reason="reconnect_listen",
            )

            # _cn_auto_connect_target expiry also restarts passive listening.
            gui._start_idle_cn_presence.reset_mock()
            gui._cn_auto_connect_target = {
                "network": net,
                "peer_ip": None,
                "attempt": 5,
                "deadline": 0.0,
            }
            gui.client = failing_client
            gui._handle_connect_result(failing_client, False, "unreachable", "MyPC", net.port)
            self.assertIsNone(gui._cn_auto_connect_target)
            gui._start_idle_cn_presence.assert_called_once_with(
                send_initial_burst=False,
                reason="cn_connect_failed",
            )

    def test_auto_update_syncs_topology_enrolls_new_client_and_handles_swap_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            net = _make_network(store, local_id="windows:srv", role="server")
            srv_g = MachineDisplayGroup("windows:srv", "MyPC", (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            cli_g = MachineDisplayGroup("windows:cli", "Laptop", (Display("d2", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            topo = DraftTopology(
                server_id="windows:srv",
                machines=(PlacedMachine(srv_g, 0, 0), PlacedMachine(cli_g, 1, 0)),
            ).validate().validated.activate(version=1)

            gui = self._bare_gui(store)
            gui._cn_active_network_id = net.network_id
            gui._role_swap_cn_id = None
            sync_mock = Mock(return_value=True)
            enroll_mock = Mock(return_value=True)
            server = SimpleNamespace(
                server_machine_id="windows:srv",
                configured_network_id=net.network_id,
                control_network=SimpleNamespace(port=28903),
                session_registry=SimpleNamespace(ready_sessions=lambda: [SimpleNamespace(peer_identity="windows:cli")]),
                sync_configured_network_topology=sync_mock,
                enroll_configured_network=enroll_mock,
            )
            gui.server = server
            self.assertTrue(gui._auto_update_configured_network(server, topo))
            sync_mock.assert_called_once_with(net.network_id, topo, store=store)
            enroll_mock.assert_not_called()

            # 2nd client joins -> silent re-enroll without preserving old network_key
            server.session_registry = SimpleNamespace(
                ready_sessions=lambda: [
                    SimpleNamespace(peer_identity="windows:cli"),
                    SimpleNamespace(peer_identity="windows:cli2"),
                ]
            )
            self.assertTrue(gui._auto_update_configured_network(server, topo))
            enroll_mock.assert_called_once()
            self.assertFalse(enroll_mock.call_args.kwargs["preserve_network_key"])
            self.assertTrue(enroll_mock.call_args.kwargs["silent"])

            # Role swap (server_machine_id changed) -> silent re-enroll preserving network_key
            enroll_mock.reset_mock()
            server.server_machine_id = "windows:cli"
            server.session_registry = SimpleNamespace(
                ready_sessions=lambda: [SimpleNamespace(peer_identity="windows:srv")]
            )
            self.assertTrue(gui._auto_update_configured_network(server, topo))
            enroll_mock.assert_called_once()
            self.assertTrue(enroll_mock.call_args.kwargs["preserve_network_key"])
            self.assertTrue(enroll_mock.call_args.kwargs["silent"])

            # Deleting active network clears cached network IDs
            gui._refresh_idle_cn_presence = Mock()
            store.remove_network(net.network_id)
            with patch("app.gui.windows_machine_id", return_value="windows:srv"):
                gui._on_cn_networks_changed()
            self.assertIsNone(gui._cn_active_network_id)
            self.assertIsNone(server.configured_network_id)
            gui._refresh_idle_cn_presence.assert_called_once()

    def test_layout_flash_helpers_overlay_and_gui_auto_connect_flash(self):
        srv_g = MachineDisplayGroup("windows:srv", "MyPC", (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
        cli_g = MachineDisplayGroup("windows:cli", "Laptop", (Display("d2", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
        topo = DraftTopology(
            server_id="windows:srv",
            machines=(PlacedMachine(srv_g, 0, 0), PlacedMachine(cli_g, 1, 0)),
        ).validate().validated.activate(version=1)

        serialized = serialize_layout_flash_cells(topo, {"windows:cli": "#42CE76"})
        parsed = parse_layout_flash_cells(serialized)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parse_layout_flash_cells([{"machine_id": "a", "display_id": "b", "x": True, "y": 0, "color": "#FFFFFF"}]), [])
        img = render_layout_flash(parsed, ("windows:srv", "d1"), 160)
        self.assertEqual(img.mode, "RGBA")
        self.assertGreater(img.height, 160)
        pos = layout_flash_position((0, 0, 1920, 1040), img.size)
        self.assertEqual(pos, (12, 12))
        self.assertEqual(layout_flash_position((1920, 0, 3840, 1080), img.size), (1932, 12))

        # Overlay lifecycle & timer cleanup
        created = []
        scheduled = []

        class _FakeNativeOverlay:
            def __init__(self):
                self.updated = None
                self.shown = False
                self.hidden = False
                self.closed = False
                created.append(self)

            def update(self, image, position):
                self.updated = (image.size, position)

            def show(self):
                self.shown = True

            def hide(self):
                self.hidden = True

            def close(self):
                self.closed = True

        cancelled = []
        fake_root = SimpleNamespace(
            after=lambda ms, cb: (scheduled.append((ms, cb)), "tok-1")[1],
            after_cancel=lambda tok: cancelled.append(tok),
        )
        flash = LayoutFlashOverlay(fake_root, overlay_factory=_FakeNativeOverlay)
        self.assertTrue(flash.flash(parsed, ("windows:srv", "d1"), (0, 0, 1920, 1040), duration_ms=3500))
        self.assertTrue(created[0].shown)
        self.assertEqual(scheduled[0][0], 3500)
        # Timer callback hides and closes permanently
        scheduled[0][1]()
        self.assertTrue(created[0].hidden)
        self.assertTrue(created[0].closed)

        # Server _finish_topology_apply on cn_auto_applying hides window + sends layout_flash + flashes Server
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            gui = self._bare_gui(store)
            gui._cn_auto_applying = True
            gui._cn_auto_connecting = True
            gui._role_swap_cn_id = None
            gui._reload_auto_applying = False
            gui._auto_restoring_topology = False
            gui._swap_auto_applying = False
            sent_messages = []
            gui.topology_editor = SimpleNamespace(
                state=SimpleNamespace(commit=Mock()),
                set_client_color=Mock(),
                _render=Mock(),
            )
            gui._sync_remote_primary = Mock()
            gui._set_topology_action_mode = Mock()
            gui._auto_update_configured_network = Mock()
            gui._notify_ready_clients = lambda _srv, msg: sent_messages.append(msg)
            gui.set_daemon_mode = Mock()
            gui._send_daemon_mode_sync = Mock()
            gui._flash_layout_banner = Mock()
            gui.toggle_daemon_mode = Mock()
            gui.server = SimpleNamespace(
                control_connected=True,
                session_registry=SimpleNamespace(
                    active_sessions=lambda: [],
                    ready_sessions=lambda: [SimpleNamespace(peer_identity="windows:cli", color="#42CE76")],
                ),
            )
            gui._finish_topology_apply(gui.server, topo, True)
            self.assertFalse(gui._cn_auto_connecting)
            gui.toggle_daemon_mode.assert_not_called()
            gui.set_daemon_mode.assert_called_once_with(True)
            gui._send_daemon_mode_sync.assert_called_once_with(True)
            self.assertEqual(sent_messages[0]["type"], "topology_applied")
            self.assertEqual(sent_messages[0]["layout_flash"]["duration_ms"], LAYOUT_FLASH_DURATION_MS)
            gui._flash_layout_banner.assert_called_once()
            self.assertEqual(gui._flash_layout_banner.call_args.args[1], ("windows:srv", "d1"))

            # Client _on_client_topology_applied flashes with Client's primary display highlighted
            gui._flash_layout_banner.reset_mock()
            gui.topology_toast = SimpleNamespace(hide=Mock())
            gui.client = SimpleNamespace(machine_id="windows:cli", display_group=cli_g)
            gui._on_client_topology_applied(gui.client, sent_messages[0])
            gui.topology_toast.hide.assert_called_once()
            gui._flash_layout_banner.assert_called_once()
            self.assertEqual(gui._flash_layout_banner.call_args.args[1], ("windows:cli", "d2"))

    def test_rejoin_after_manual_disconnect_auto_applies_and_clears_warning_toast(self):
        from app.windows_displays import display_group_to_message

        srv_g = MachineDisplayGroup("windows:srv", "MyPC", (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
        cli_g = MachineDisplayGroup("windows:cli", "ParthSurface", (Display("d2", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
        topo = DraftTopology(
            server_id="windows:srv",
            machines=(PlacedMachine(srv_g, 0, 0), PlacedMachine(cli_g, 1, 0)),
        ).validate().validated.activate(version=2)

        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            _priv, srv_pub = store.load_or_create_signing_key()
            cli_pub = generate_signing_keypair()[1]
            from app.configured_networks import serialize_topology_for_network

            net = store.upsert_network(
                ConfiguredNetwork(
                    network_id=generate_network_id(),
                    name="Desk Pair",
                    network_key=generate_network_key(),
                    port=28903,
                    members=(
                        ConfiguredMember("windows:srv", "MyPC", "server", srv_pub, "aa" * 32),
                        ConfiguredMember("windows:cli", "ParthSurface", "client", cli_pub, "bb" * 32),
                    ),
                    topology=serialize_topology_for_network(topo),
                )
            )
            gui = self._bare_gui(store)
            gui._cn_pending_topology = None
            gui._cn_active_network_id = None
            gui._pending_role_swap_layout = None
            gui._reload_restore_pending = None
            gui._auto_restore_machine_ids = {"windows:cli"}
            gui._auto_restore_topology_snapshot = topo
            gui._auto_restore_warning_timer = "warn-1"
            gui.display_warning_toast = SimpleNamespace(hide=Mock())
            gui._save_connected_client_machine = Mock()
            gui._record_topology_rescan_inventory = Mock(return_value=False)
            cancelled = []
            gui.after_cancel = lambda tok: cancelled.append(tok)

            session = SimpleNamespace(
                session_id="s-1",
                peer_identity="windows:cli",
                configured_network_id=net.network_id,
                display_inventory=None,
                color="#42CE76",
                draft_placement=None,
            )
            server = SimpleNamespace(
                configured_network_id=None,
                routing_suspended=True,
                session_registry=SimpleNamespace(
                    get=lambda sid: session if sid == "s-1" else None,
                    ready_sessions=lambda: [session],
                ),
            )
            gui.server = server
            draft = DraftTopology(
                server_id="windows:srv",
                machines=(PlacedMachine(srv_g, 0, 0), PlacedMachine(cli_g, 1, 0)),
            )
            applied = []
            gui.topology_editor = SimpleNamespace(
                state=SimpleNamespace(active=topo, draft=draft, move_machine=Mock()),
                add_client=Mock(return_value=True),
                set_client_color=Mock(),
                _render=Mock(),
                apply_current_draft=lambda: applied.append(gui._cn_auto_applying),
            )
            gui._on_server_display_inventory(
                server,
                {"session_id": "s-1", "inventory": display_group_to_message(cli_g)},
            )
            self.assertEqual(applied, [True])
            self.assertIn("warn-1", cancelled)
            self.assertIsNone(gui._auto_restore_topology_snapshot)
            gui.display_warning_toast.hide.assert_called_once()

            # _finish_topology_apply also hides any lingering disconnect toast unconditionally.
            gui.display_warning_toast.hide.reset_mock()
            gui._cn_auto_applying = True
            gui._cn_auto_connecting = True
            gui._role_swap_cn_id = None
            gui._reload_auto_applying = False
            gui._auto_restoring_topology = False
            gui._swap_auto_applying = False
            gui.topology_editor.state.commit = Mock()
            gui._sync_remote_primary = Mock()
            gui._set_topology_action_mode = Mock()
            gui._auto_update_configured_network = Mock()
            gui._notify_ready_clients = Mock()
            gui.set_daemon_mode = Mock()
            gui._send_daemon_mode_sync = Mock()
            gui._flash_layout_banner = Mock()
            server.control_connected = True
            server.session_registry.active_sessions = lambda: []
            gui._finish_topology_apply(server, topo, True)
            gui.display_warning_toast.hide.assert_called_once()
            gui.set_daemon_mode.assert_called_once_with(True)
            gui._send_daemon_mode_sync.assert_called_once_with(True)
            gui._flash_layout_banner.assert_called_once()

    def test_cursor_spinner_overlay_renders_purple_wheel_and_follows_cursor(self):
        from app.remote_map import render_cursor_spinner_frame
        from app.windows_map_overlay import CursorSpinnerOverlay

        frame = render_cursor_spinner_frame(45.0, size=44)
        self.assertEqual(frame.size, (44, 44))
        self.assertEqual(frame.mode, "RGBA")

        created = []
        scheduled = []

        class _FakeNativeOverlay:
            def __init__(self):
                self.updates = []
                self.shown = False
                self.hidden = False
                self.closed = False
                created.append(self)

            def update(self, image, position):
                self.updates.append((image.size, position))

            def show(self):
                self.shown = True

            def hide(self):
                self.hidden = True

            def close(self):
                self.closed = True

        cancelled = []
        fake_root = SimpleNamespace(
            after=lambda ms, cb: (scheduled.append((ms, cb)), f"tok-{len(scheduled)}")[1],
            after_cancel=lambda tok: cancelled.append(tok),
        )
        spinner = CursorSpinnerOverlay(
            fake_root,
            overlay_factory=_FakeNativeOverlay,
            cursor_pos_fn=lambda: (500, 300),
        )
        self.assertTrue(spinner.start(max_duration_ms=25000))
        self.assertTrue(created[0].shown)
        self.assertEqual(created[0].updates[0], ((44, 44), (478, 278)))
        spinner.stop()
        self.assertTrue(created[0].hidden)
        self.assertTrue(created[0].closed)
        self.assertTrue(cancelled)


if __name__ == "__main__":
    unittest.main()
