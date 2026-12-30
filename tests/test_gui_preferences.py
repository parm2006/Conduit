import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.firewall import FirewallInspection, FirewallState
from app.firewall_onboarding import FirewallSetupOutcome, FirewallSetupResult
from app.gui import (
    ConduitGUI, _firewall_conflict_text, configure_main_window, parse_port,
    restore_saved_role,
    write_status_message,
)
from app.preferences import UserPreferences
from app.display_topology import (
    Display,
    DraftTopology,
    MachineDisplayGroup,
    NativeRect,
    PlacedMachine,
)


class Button:
    def __init__(self):
        self.state = None

    def configure(self, **values):
        self.state = values.get("state", self.state)

    def pack(self, **values):
        return None

    def pack_forget(self):
        return None


class ConfigWidget:
    def __init__(self):
        self.values = {}
        self.visible = True

    def configure(self, **values):
        self.values.update(values)

    def pack(self, **values):
        self.visible = True

    def pack_forget(self):
        self.visible = False


class ValueWidget(ConfigWidget):
    def __init__(self, value=""):
        super().__init__()
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value

    def delete(self, start, end):
        self.value = ""

    def insert(self, index, value):
        self.value = str(value)


class PreferencesTests(unittest.TestCase):
    @staticmethod
    def _machine(machine_id, name):
        return MachineDisplayGroup(
            machine_id=machine_id,
            windows_name=name,
            displays=(
                Display(
                    display_id=f"{machine_id}-display",
                    rect=NativeRect(0, 0, 1920, 1080),
                    work_rect=NativeRect(0, 0, 1920, 1040),
                    dpi_percent=125,
                    orientation=0,
                    primary=True,
                ),
            ),
        )

    def test_legacy_successful_hosts_and_saved_ips_are_never_loaded_or_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed = UserPreferences(root)
            seed.save_role("server")
            payload = json.loads((root / "preferences.json").read_text(encoding="utf-8"))
            payload["successful_hosts"] = [{"ip": "192.168.86.87", "port": 28903}]
            payload["saved_machines"] = [
                {
                    "role": "server",
                    "mac": "b8-9a-2a-12-ad-9f",
                    "name": "ParthPC",
                    "ip": "192.168.86.208",
                    "port": 28903,
                    "machine_id": "windows:srv-1",
                    "fingerprint": "aa" * 32,
                }
            ]
            (root / "preferences.json").write_text(
                json.dumps(payload),
                encoding="utf-8",
            )
            store = UserPreferences(root)
            self.assertFalse(hasattr(store, "save_successful_host"))
            self.assertEqual(store.load_successful_hosts(), [])
            servers = store.load_saved_machines("server")
            self.assertEqual(len(servers), 1)
            self.assertNotIn("ip", servers[0])
            self.assertEqual(servers[0]["mac"], "B8:9A:2A:12:AD:9F")
            self.assertEqual(servers[0]["name"], "ParthPC")
            self.assertEqual(servers[0]["port"], 28903)
            self.assertEqual(servers[0]["machine_id"], "windows:srv-1")
            self.assertEqual(servers[0]["fingerprint"], "aa" * 32)

            store.purge_legacy_ips()
            reloaded_text = (root / "preferences.json").read_text(encoding="utf-8")
            self.assertNotIn("successful_hosts", reloaded_text)
            self.assertNotIn("192.168.", reloaded_text)
            self.assertNotIn('"ip"', reloaded_text)
            reloaded = UserPreferences(root)
            self.assertEqual(reloaded.load_role(), "server")
            self.assertEqual(reloaded.load_saved_machines("server")[0]["mac"], "B8:9A:2A:12:AD:9F")

    def test_invalid_saved_machines_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "preferences.json").write_text(
                json.dumps(
                    {
                        "saved_machines": [
                            {"role": "server", "mac": "B8:9A:2A:12:AD:9F", "name": "ParthPC", "port": 28903},
                            {"role": "server", "mac": "00:00:00:00:00:00", "name": "BadMac", "port": 28903},
                            {"role": "server", "mac": "CC:F4:11:5F:82:FB", "name": "BadPort", "port": 65534},
                            {"role": "server", "mac": "DD:11:22:33:44:55", "name": "DupPort", "port": None},
                            "wrong-shape",
                        ]
                    }
                ),
                encoding="utf-8",
            )
            loaded = UserPreferences(root).load_saved_machines("server")
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["mac"], "B8:9A:2A:12:AD:9F")
            self.assertNotIn("ip", loaded[0])

    def test_client_position_round_trips_and_preserves_saved_role(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = UserPreferences(root)
            store.save_role("server")
            store.save_client_position("left")

            reloaded = UserPreferences(root)
            self.assertEqual(reloaded.load_role(), "server")
            self.assertEqual(reloaded.load_client_position(), "left")

            reloaded.save_role("client")
            self.assertEqual(UserPreferences(root).load_client_position(), "left")

    def test_client_position_defaults_to_right_and_rejects_invalid_values(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserPreferences(Path(directory))

            self.assertEqual(store.load_client_position(), "right")
            with self.assertRaises(ValueError):
                store.save_client_position("diagonal")

    def test_server_port_persistence_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserPreferences(Path(directory))
            self.assertEqual(store.load_server_port(), 28903)

            store.save_server_port(5005)
            self.assertEqual(UserPreferences(Path(directory)).load_server_port(), 5005)

            with self.assertRaises(ValueError):
                store.save_server_port(70000)

    def test_server_port_is_limited_to_three_consecutive_lanes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserPreferences(Path(directory))
            for port in (1, 5000, 65533):
                with self.subTest(port=port):
                    store.save_server_port(port)
                    self.assertEqual(store.load_server_port(), port)
            for port in (65534, 65535):
                with self.subTest(port=port):
                    with self.assertRaises(ValueError):
                        store.save_server_port(port)

    def test_loaded_out_of_range_server_port_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "preferences.json").write_text(
                '{"server_port":65534}',
                encoding="utf-8",
            )

            self.assertEqual(UserPreferences(root).load_server_port(), 28903)

    def test_role_store_round_trips_only_supported_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserPreferences(Path(directory))
            self.assertIsNone(store.load_role())
            store.save_role("client")
            self.assertEqual(UserPreferences(Path(directory)).load_role(), "client")
            with self.assertRaises(ValueError):
                store.save_role("daemon")

    def test_corrupt_preferences_fall_back_without_exposing_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.json"
            path.write_text("private invalid data", encoding="utf-8")

            with self.assertLogs("app.preferences", level="ERROR") as logs:
                self.assertIsNone(UserPreferences(Path(directory)).load_role())
            self.assertNotIn("private invalid data", "\n".join(logs.output))

    def test_active_topology_round_trips_without_replacing_other_preferences(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = UserPreferences(root)
            store.save_role("server")
            server = self._machine("server-trust", "ParthPC")
            client = self._machine("client-trust", "ParthSurface")
            active = DraftTopology(
                server_id=server.machine_id,
                machines=(
                    PlacedMachine(server, 0, 0),
                    PlacedMachine(client, 1, 0),
                ),
            ).validate().validated.activate(version=4)

            store.save_active_topology(active)
            loaded = UserPreferences(root).load_active_topology()

            self.assertEqual(loaded, active)

    def test_active_topology_can_be_cleared_without_replacing_other_preferences(self):
        with tempfile.TemporaryDirectory() as root:
            store = UserPreferences(root)
            store.save_role("server")
            store.save_active_topology(None)

            self.assertIsNone(store.load_active_topology())
            self.assertEqual(store.load_role(), "server")
            self.assertEqual(UserPreferences(root).load_role(), "server")

    def test_legacy_position_seeds_a_draft_only_when_no_new_topology_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = UserPreferences(root)
            server = self._machine("server", "ParthPC")
            client = self._machine("client", "ParthSurface")
            store.save_client_position("left")

            seeded = store.load_or_seed_draft(server, client)

            self.assertEqual(
                tuple((machine.group.machine_id, machine.x, machine.y) for machine in seeded.machines),
                (("server", 0, 0), ("client", -1, 0)),
            )

            active = seeded.validate().validated.activate(version=8)
            store.save_active_topology(active)
            store.save_client_position("bottom")

            restored = store.load_or_seed_draft(server, client)

            self.assertEqual(restored.machines, active.machines)

    def test_invalid_topology_version_is_ignored_without_exposing_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = UserPreferences(root)
            server = self._machine("server", "ParthPC")
            active = DraftTopology(
                server_id="server",
                machines=(PlacedMachine(server, 0, 0),),
            ).validate().validated.activate(version=1)
            store.save_active_topology(active)
            values = json.loads(store.path.read_text(encoding="utf-8"))
            values["active_topology"]["activation_version"] = "private bad version"
            store.path.write_text(json.dumps(values), encoding="utf-8")

            loaded = UserPreferences(root).load_active_topology()

            self.assertIsNone(loaded)


class SuccessfulRoleTimingTests(unittest.TestCase):
    def test_successful_connection_never_saves_raw_ip_and_updates_live_ip_label(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = object()
            gui = ConduitGUI.__new__(ConduitGUI)
            gui.client = source
            gui.preferences = UserPreferences(root)
            gui.known_hosts = []
            gui.client_ip_entry = ValueWidget("192.168.86.208")
            gui.client_port_entry = ValueWidget("28903")
            gui.client_resolved_ip_label = ConfigWidget()
            gui.client_connect_btn = Button()
            gui.client_disconnect_btn = Button()
            gui._set_status = lambda *args, **kwargs: None

            gui._handle_connect_result(
                source,
                True,
                None,
                "192.168.86.208",
                28903,
            )

            self.assertEqual(gui.preferences.load_successful_hosts(), [])
            self.assertEqual(gui.preferences.load_saved_machines("server"), [])
            prefs_file = root / "preferences.json"
            if prefs_file.exists():
                self.assertNotIn("192.168.86.208", prefs_file.read_text(encoding="utf-8"))
            self.assertEqual(
                gui.client_resolved_ip_label.values["text"],
                "Connected IP: 192.168.86.208",
            )

    def test_failed_connection_does_not_save_attempted_host(self):
        with tempfile.TemporaryDirectory() as directory:
            source = object()
            gui = ConduitGUI.__new__(ConduitGUI)
            gui.client = source
            gui.preferences = UserPreferences(Path(directory))
            gui.known_hosts = []
            gui.client_ip_entry = ValueWidget("192.168.86.87")
            gui.client_port_entry = ValueWidget("28903")
            gui.client_connect_btn = Button()
            gui.client_disconnect_btn = Button()
            gui._set_status = lambda *args, **kwargs: None

            gui._handle_connect_result(
                source,
                False,
                "timed out",
                "192.168.86.87",
                28903,
            )

            self.assertEqual(gui.preferences.load_successful_hosts(), [])
            self.assertEqual(gui.preferences.load_saved_machines("server"), [])

    def test_client_unexpected_disconnect_auto_reconnects_via_mac_silently(self):
        from types import SimpleNamespace
        from app.network import IncorrectPassword

        with tempfile.TemporaryDirectory() as directory:
            scheduled = []
            next_token = [0]
            gui = ConduitGUI.__new__(ConduitGUI)
            gui.preferences = UserPreferences(Path(directory))
            gui._saved_server_display_map = {}
            gui.client_ip_entry = ValueWidget("192.168.4.25")
            gui.client_port_entry = ValueWidget("28903")
            gui.client_password_entry = ValueWidget("secret")
            gui.client_resolved_ip_label = ConfigWidget()
            gui.client_connect_btn = Button()
            gui.client_disconnect_btn = Button()
            gui._set_status = lambda *args, **kwargs: None
            visible_calls = []
            gui.ensure_visible = lambda: visible_calls.append(True)
            gui._hide_connection_toasts = lambda: None
            warnings = []
            gui._show_client_disconnect_warning = lambda who: warnings.append(who)

            def fake_after(delay, fn):
                next_token[0] += 1
                token = f"after-{next_token[0]}"
                scheduled.append((token, delay, fn))
                return token

            gui.after = fake_after
            gui.after_cancel = lambda token: None

            source = SimpleNamespace(
                password="secret",
                control_connected=False,
                disconnect=lambda: None,
                control_network=SimpleNamespace(
                    session_info={
                        "server_ip": "192.168.4.25",
                        "server_windows_name": "ParthPC",
                        "server_mac_address": "B8:9A:2A:12:AD:9F",
                        "server_machine_id": "windows:srv-1",
                        "server_fingerprint": "bb" * 32,
                    }
                ),
            )
            gui.client = source
            gui._handle_connect_result(source, True, None, "192.168.4.25", 28903)

            # Unexpected drop schedules silent MAC-only reconnect without popping GUI.
            gui._finish_client_disconnect(source, {"session_id": "s1"})
            self.assertEqual(visible_calls, [])
            self.assertEqual(warnings, [])
            self.assertEqual(gui.client_resolved_ip_label.values["text"], "MAC: B8:9A:2A:12:AD:9F")
            self.assertTrue(gui._client_auto_reconnecting)
            self.assertEqual(scheduled[-1][1], 1000)

            started_calls = []
            gui._start_client_connection = lambda **kw: started_calls.append(kw)
            scheduled.pop()[2]()
            self.assertEqual(len(started_calls), 1)
            self.assertTrue(started_calls[0]["auto_reconnect"])
            self.assertEqual(started_calls[0]["saved_record"]["mac"], "B8:9A:2A:12:AD:9F")
            self.assertNotIn("ip", started_calls[0]["saved_record"])

            # Transient failure stays silent on first retries and re-schedules.
            retry_source = SimpleNamespace(
                password="secret",
                control_network=SimpleNamespace(last_error=TimeoutError("wifi blip")),
            )
            gui.client = retry_source
            gui._handle_connect_result(retry_source, False, "timed out", "ParthPC", 28903)
            self.assertTrue(gui._client_auto_reconnecting)
            self.assertEqual(visible_calls, [])
            self.assertEqual(scheduled[-1][1], 2000)

            # Auth error aborts auto-reconnect and reveals GUI.
            bad_pw_source = SimpleNamespace(
                password="secret",
                control_network=SimpleNamespace(last_error=IncorrectPassword("bad password")),
            )
            gui.client = bad_pw_source
            gui._handle_connect_result(bad_pw_source, False, "Incorrect password", "ParthPC", 28903)
            self.assertFalse(gui._client_auto_reconnecting)
            self.assertEqual(visible_calls, [True])

    def test_server_unexpected_disconnect_auto_restores_matching_topology(self):
        from types import SimpleNamespace
        from app.topology_editor import TopologyEditorState
        from app.windows_displays import display_group_to_message

        server_group = MachineDisplayGroup(
            "windows:srv-1",
            "ParthPC",
            (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),),
        )
        client_group = MachineDisplayGroup(
            "windows:cli-1",
            "ParthSurface",
            (Display("c1", NativeRect(0, 0, 2496, 1664), 150, 0, True),),
        )
        initial_active = DraftTopology(
            server_group.machine_id,
            (PlacedMachine(server_group, 0, 0),),
        ).validate().validated.activate(0)
        state = TopologyEditorState(initial_active)
        self.assertTrue(state.add_client(client_group))
        self.assertTrue(state.move_machine("windows:cli-1", 1, 0))
        validated = state.draft.validate().validated
        active = validated.activate(1)
        state.commit(active)

        with tempfile.TemporaryDirectory() as directory:
            delayed = {}
            cancelled = []
            visible_calls = []
            warnings = []
            restore_flags = []
            counter = [0]

            gui = ConduitGUI.__new__(ConduitGUI)
            gui.preferences = UserPreferences(Path(directory))
            gui._auto_restoring_topology = False
            gui._auto_restore_machine_ids = set()
            gui._auto_restore_topology_snapshot = None
            gui._auto_restore_warning_timer = None
            gui._server_stopping = False
            gui.remote_view = None
            gui._set_status = lambda *args, **kwargs: None
            gui._set_topology_action_mode = lambda _mode: True
            gui._notify_ready_clients = lambda *_a, **_kw: None
            gui._reconcile_ready_topology_draft = lambda _src: None
            gui._record_topology_rescan_inventory = lambda *_a, **_kw: False
            gui._show_client_disconnect_warning = lambda name: warnings.append(name)
            gui.ensure_visible = lambda: visible_calls.append(True)
            gui.toggle_daemon_mode = lambda: restore_flags.append("toggled_daemon")

            def fake_after(delay, fn):
                if delay == 0:
                    fn()
                    return "after-0"
                counter[0] += 1
                tok = f"timer-{counter[0]}"
                delayed[tok] = (delay, fn)
                return tok

            gui.after = fake_after
            gui.after_cancel = lambda tok: (delayed.pop(tok, None), cancelled.append(tok))

            session_obj = SimpleNamespace(
                session_id="s1",
                peer_identity="windows:cli-1",
                windows_name="ParthSurface",
                peer_mac="C4:CB:76:9D:F4:9D",
                color="#3b82f6",
                draft_placement=None,
                replacement_color=None,
                display_inventory=None,
            )
            server = SimpleNamespace(
                control_connected=True,
                routing_suspended=False,
                control_network=SimpleNamespace(send_message=lambda *a, **kw: True),
                session_registry=SimpleNamespace(
                    get=lambda sid: session_obj if sid == "s1" else None,
                    active_sessions=lambda: [session_obj],
                ),
            )
            gui.server = server

            def apply_draft():
                restore_flags.append(bool(gui.__dict__.get("_auto_restoring_topology")))
                cand = state.draft.validate().validated.activate(state.active.version + 1)
                gui._finish_topology_apply(server, cand, True)

            gui.topology_editor = SimpleNamespace(
                state=state,
                remove_client=lambda mid: state.remove_client(mid),
                add_client=lambda grp: state.add_client(grp),
                set_client_color=lambda mid, col: state.set_client_color(mid, col),
                _render=lambda: None,
                apply_current_draft=apply_draft,
            )

            gui._on_server_client_disconnected(
                {"session_id": "s1", "peer_identity": "windows:cli-1", "windows_name": "ParthSurface"}
            )
            self.assertEqual(gui._auto_restore_machine_ids, {"windows:cli-1"})
            self.assertEqual(warnings, [])
            self.assertEqual(len(delayed), 1)
            warn_token, (warn_delay, _) = next(iter(delayed.items()))
            self.assertEqual(warn_delay, 8000)

            gui._on_server_client_connected({"session_id": "s1"})
            self.assertEqual(visible_calls, [])

            gui._on_server_display_inventory(
                server,
                {"session_id": "s1", "inventory": display_group_to_message(client_group)},
            )
            self.assertIn(warn_token, cancelled)
            self.assertEqual(restore_flags, [True])
            self.assertEqual(visible_calls, [])
            self.assertEqual(state.active.version, 2)
            placed_client = next(p for p in state.active.machines if p.group.machine_id == "windows:cli-1")
            self.assertEqual((placed_client.x, placed_client.y), (1, 0))
            self.assertFalse(gui._auto_restoring_topology)

            # Intentional client disconnect clears pending auto-restore state.
            gui._on_server_client_disconnected(
                {"session_id": "s1", "peer_identity": "windows:cli-1", "windows_name": "ParthSurface"}
            )
            self.assertTrue(gui._auto_restore_machine_ids)
            gui._on_disconnect_notice({"session_id": "s1", "reason": "client_disconnecting"})
            self.assertEqual(gui._auto_restore_machine_ids, set())
            self.assertIsNone(gui._auto_restore_topology_snapshot)

    def test_every_server_start_reinspects_firewall(self):
        class Onboarding:
            busy = False
            executable_path = r"C:\Program Files\Conduit\Conduit.exe"

            def __init__(self):
                self.calls = 0
                self.inspection = FirewallInspection(
                    FirewallState.READY,
                    "rule_ready",
                )

            def refresh(self, port):
                self.calls += 1
                self.inspection = FirewallInspection(
                    FirewallState.READY if self.calls == 1 else FirewallState.MISSING,
                    "rule_ready" if self.calls == 1 else "rule_missing",
                )

        onboarding = Onboarding()
        starts = []
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.server_port_entry = ValueWidget("28903")
        gui.server_password_entry = ValueWidget("secret")
        gui.firewall_onboarding = onboarding
        gui._render_firewall_inspection = lambda value: None
        gui._start_server_after_firewall = lambda *args: starts.append(args)

        with patch("app.gui.ask_firewall_start_choice", return_value="cancel"):
            gui.start_server()
            gui.start_server()

        self.assertEqual(onboarding.calls, 2)
        self.assertEqual(starts, [(28903, "secret")])

    def test_conflict_copy_discloses_exact_scope_and_shared_python_effect(self):
        from app.firewall import FirewallRuleSpec

        spec = FirewallRuleSpec(r"C:\Python314\python.exe", 28903)

        message = _firewall_conflict_text(spec)

        self.assertIn(spec.executable_path, message)
        self.assertIn("28903-28905", message)
        self.assertIn("LocalSubnet", message)
        self.assertIn("Private, Domain, and Public", message)
        self.assertIn("Internet traffic stays blocked", message)
        self.assertIn("other Python applications may share", message)

    def test_server_and_client_base_port_parser_reserves_three_lanes(self):
        for port in (1, 5000, 65533):
            with self.subTest(port=port):
                self.assertEqual(parse_port(str(port)), port)
        for port in (0, 65534, 65535, 70000):
            with self.subTest(port=port):
                self.assertIsNone(parse_port(str(port)))

    def test_scalar_layout_selector_is_not_part_of_the_gui_contract(self):
        self.assertFalse(hasattr(ConduitGUI, "set_layout_position"))

    def test_invalid_ports_show_actionable_status_without_starting_or_connecting(self):
        class Entry:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        statuses = []
        server_gui = ConduitGUI.__new__(ConduitGUI)
        server_gui.server_port_entry = Entry("not-a-port")
        server_gui.server_password_entry = Entry("secret")
        server_gui._set_status = lambda message, color, **kwargs: statuses.append((message, color))

        server_gui.start_server()

        client_gui = ConduitGUI.__new__(ConduitGUI)
        client_gui.client_ip_entry = Entry("192.0.2.1")
        client_gui.client_port_entry = Entry("70000")
        client_gui.client_password_entry = Entry("secret")
        client_gui._set_status = lambda message, color, **kwargs: statuses.append((message, color))

        client_gui.connect_client()

        self.assertEqual(
            statuses,
            [
                (
                    "Status: Invalid port\n"
                    "Enter a base port from 1 to 65533.",
                    "red",
                ),
                (
                    "Status: Invalid port\n"
                    "Enter a base port from 1 to 65533.",
                    "red",
                ),
            ],
        )

    def test_firewall_status_row_renders_all_states_and_actions(self):
        expected = {
            FirewallState.READY: ("Firewall: Ready", None),
            FirewallState.MISSING: ("Firewall: Setup required", "Configure"),
            FirewallState.STALE: ("Firewall: Repair required", "Repair"),
            FirewallState.DEVELOPMENT: (
                "Firewall: Development rule",
                "View help",
            ),
            FirewallState.CONFLICT: (
                "Firewall: Connection blocked",
                "Repair",
            ),
            FirewallState.PUBLIC_ONLY: (
                "Firewall: Ready (Public Wi-Fi)",
                "View help",
            ),
            FirewallState.MANAGED: (
                "Firewall: Managed by administrator",
                "View help",
            ),
            FirewallState.UNAVAILABLE: (
                "Firewall: Unavailable",
                "View help",
            ),
        }
        for state, (label, action) in expected.items():
            with self.subTest(state=state):
                gui = ConduitGUI.__new__(ConduitGUI)
                gui.firewall_status_label = ConfigWidget()
                gui.firewall_action_btn = ConfigWidget()
                gui._render_firewall_inspection(
                    FirewallInspection(state, "safe_reason")
                )
                self.assertEqual(
                    gui.firewall_status_label.values["text"],
                    label,
                )
                if action is None:
                    self.assertFalse(gui.firewall_action_btn.visible)
                else:
                    self.assertEqual(
                        gui.firewall_action_btn.values["text"],
                        action,
                    )
                    self.assertTrue(gui.firewall_action_btn.visible)

    def test_valid_port_edit_schedules_inspection_without_configuration(self):
        calls = []
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.server_port_entry = type(
            "Entry",
            (),
            {"get": lambda self: "5000"},
        )()
        gui._firewall_refresh_token = None
        gui.after = lambda delay, callback: calls.append(("after", delay, callback)) or 12
        gui.after_cancel = lambda token: calls.append(("cancel", token))
        gui._refresh_firewall_status = lambda: calls.append(("refresh",))

        gui._schedule_firewall_refresh()

        self.assertEqual(calls[0][:2], ("after", 250))
        self.assertNotIn(("refresh",), calls)
        calls[0][2]()
        self.assertIn(("refresh",), calls)

    def test_firewall_start_choices_latch_the_requested_behavior(self):
        class Entry:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        for choice, expected_starts, expected_configures in (
            ("configure", 1, 1),
            ("without_setup", 1, 0),
            ("cancel", 0, 0),
        ):
            with self.subTest(choice=choice):
                starts = []
                configures = []

                class Onboarding:
                    busy = False
                    executable_path = (
                        r"C:\Program Files\Conduit\Conduit.exe"
                    )
                    inspection = FirewallInspection(
                        FirewallState.MISSING,
                        "rule_missing",
                    )

                    def refresh(self, port):
                        return None

                    def configure_async(
                        self,
                        port,
                        *,
                        consent,
                        on_complete=None,
                        on_ready=None,
                    ):
                        configures.append(port)
                        self.inspection = FirewallInspection(
                            FirewallState.READY,
                            "rule_ready",
                        )
                        if on_ready:
                            on_ready()
                        result = FirewallSetupResult(
                            FirewallSetupOutcome.READY,
                            self.inspection,
                        )
                        if on_complete:
                            on_complete(result)
                        return result

                gui = ConduitGUI.__new__(ConduitGUI)
                gui.server_port_entry = Entry("5000")
                gui.server_password_entry = Entry("secret")
                gui.firewall_onboarding = Onboarding()
                gui.server_start_btn = Button()
                gui._render_firewall_inspection = lambda value: None
                gui._set_status = lambda *args, **kwargs: None
                gui._start_server_after_firewall = (
                    lambda port, password: starts.append((port, password))
                )

                with patch(
                    "app.gui.ask_firewall_start_choice",
                    return_value=choice,
                ):
                    gui.start_server()

                self.assertEqual(len(starts), expected_starts)
                self.assertEqual(len(configures), expected_configures)
                if choice == "without_setup":
                    self.assertTrue(gui._firewall_start_warning)

    def test_conflict_allows_only_repair_or_cancel_and_latches_start_values(self):
        class Entry:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        starts = []
        configures = []

        class Onboarding:
            busy = False
            executable_path = r"C:\Python314\python.exe"
            inspection = FirewallInspection(
                FirewallState.CONFLICT,
                "block_conflict",
            )

            def refresh(self, port):
                return None

            def configure_async(
                self,
                port,
                *,
                consent,
                on_complete=None,
                on_ready=None,
            ):
                configures.append((port, consent(None)))
                self.inspection = FirewallInspection(
                    FirewallState.READY,
                    "rule_ready",
                )
                if on_ready:
                    on_ready()
                result = FirewallSetupResult(
                    FirewallSetupOutcome.READY,
                    self.inspection,
                )
                if on_complete:
                    on_complete(result)
                return result

        gui = ConduitGUI.__new__(ConduitGUI)
        gui.server_port_entry = Entry("28903")
        gui.server_password_entry = Entry("latched-secret")
        gui.firewall_onboarding = Onboarding()
        gui.server_start_btn = Button()
        gui._render_firewall_inspection = lambda value: None
        gui._set_status = lambda *args, **kwargs: None
        gui._start_server_after_firewall = (
            lambda port, password: starts.append((port, password))
        )

        with patch(
            "app.gui.ask_firewall_start_choice",
            return_value="repair",
        ) as choice:
            gui.start_server()

        self.assertEqual(configures, [(28903, True)])
        self.assertEqual(starts, [(28903, "latched-secret")])
        self.assertTrue(choice.call_args.kwargs["repair_required"])

    def test_conflict_cancel_never_starts_or_configures(self):
        class Entry:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        class Onboarding:
            busy = False
            executable_path = r"C:\Program Files\Conduit\Conduit.exe"
            inspection = FirewallInspection(
                FirewallState.CONFLICT,
                "block_conflict",
            )

            def refresh(self, port):
                return None

        starts = []
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.server_port_entry = Entry("28903")
        gui.server_password_entry = Entry("secret")
        gui.firewall_onboarding = Onboarding()
        gui._render_firewall_inspection = lambda value: None
        gui._start_server_after_firewall = lambda *args: starts.append(args)

        with patch(
            "app.gui.ask_firewall_start_choice",
            return_value="cancel",
        ) as choice:
            gui.start_server()

        self.assertEqual(starts, [])
        self.assertTrue(choice.call_args.kwargs["repair_required"])

    def test_client_role_is_saved_only_after_successful_full_connection(self):
        roles = []
        source = object()
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.client = source
        gui.preferences = type("Preferences", (), {"save_role": lambda self, role: roles.append(role)})()
        gui.client_connect_btn = Button()
        gui.client_disconnect_btn = Button()
        gui._set_status = lambda message, color, **kwargs: None
        gui.save_known_host = lambda ip, port: None

        gui._handle_connect_result(source, False, "Incorrect password", "host", 5000)
        self.assertEqual(roles, [])

        gui._handle_connect_result(source, True, None, "host", 5000)
        self.assertEqual(roles, ["client"])

    def test_unwritable_preferences_do_not_break_a_successful_connection(self):
        statuses = []
        source = object()
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.client = source
        gui.preferences = type(
            "Preferences", (),
            {
                "save_role": lambda self, role: (_ for _ in ()).throw(
                    PermissionError("private path detail")
                )
            },
        )()
        gui.client_connect_btn = Button()
        gui.client_disconnect_btn = Button()
        gui._set_status = lambda message, color, **kwargs: statuses.append((message, color))
        gui.save_known_host = lambda ip, port: None

        with self.assertLogs("app.gui", level="ERROR") as logs:
            gui._handle_connect_result(source, True, None, "host", 5000)

        self.assertEqual(statuses, [("Status: Connected to host:5000", "green")])
        self.assertNotIn("private path detail", "\n".join(logs.output))

    def test_server_role_is_saved_only_after_listener_starts(self):
        roles = []
        statuses = []

        class Entry:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        class Network:
            def register_callback(self, event, callback):
                return None

        class Server:
            def __init__(self, starts):
                self.starts = starts
                self.control_network = Network()
                self.identity = type("Identity", (), {"cert_path": "cert", "recovered": False})()

            def set_screen_size(self, width, height):
                return None

            def start(self):
                return self.starts

            def stop(self):
                return None

        gui = ConduitGUI.__new__(ConduitGUI)
        gui.server_port_entry = Entry("5000")
        gui.server_password_entry = Entry("secret")
        gui.server = None
        gui.overlay = object()
        gui.show_overlay = lambda: None
        gui.hide_overlay = lambda: None
        gui._on_transfer_status = lambda status: None
        gui._on_server_client_connected = lambda data: None
        gui._on_server_client_disconnected = lambda data: None
        gui.winfo_screenwidth = lambda: 1920
        gui.winfo_screenheight = lambda: 1080
        gui._set_status = lambda message, color, **kwargs: statuses.append((message, color))
        gui.server_start_btn = Button()
        gui.server_stop_btn = Button()
        gui.preferences = type("Preferences", (), {"save_role": lambda self, role: roles.append(role)})()

        with patch("app.gui.ConduitServer", return_value=Server(False)):
            gui.start_server()
        self.assertEqual(roles, [])
        self.assertEqual(
            statuses[-1],
            (
                "Status: Could not start server\n"
                "Close any other Conduit server (including the installed app), or choose a different port.",
                "red",
            ),
        )

        with (
            patch("app.gui.ConduitServer", return_value=Server(True)),
            patch("app.gui.certificate_fingerprint", return_value="ab" * 32),
        ):
            gui.start_server()
        self.assertEqual(roles, ["server"])


class FixedWindowConfigurationTests(unittest.TestCase):
    @staticmethod
    def _status_gui():
        class Textbox:
            def __init__(self):
                self.text = ""

            def configure(self, **kwargs):
                pass

            def delete(self, start, end):
                self.text = ""

            def insert(self, index, text, tags=None):
                self.text += text

            def tag_config(self, name, **kwargs):
                pass

        gui = ConduitGUI.__new__(ConduitGUI)
        gui.status_text = Textbox()
        return gui

    def test_problem_status_displays_supplied_error_code(self):
        gui = self._status_gui()

        gui._set_status("Status: Could not start server", "red", error_code="9")

        self.assertEqual(
            gui.status_text.text,
            "Status: Could not start server\nError Code 9",
        )

    def test_problem_status_defaults_to_error_code_xx(self):
        gui = self._status_gui()

        gui._set_status("Status: Failure", "red")

        self.assertEqual(gui.status_text.text, "Status: Failure\nError Code XX")

    def test_client_problem_status_displays_client_initial(self):
        gui = self._status_gui()

        gui._set_status(
            "Status: Client failed",
            "orange",
            error_code="20",
            client_name=" Bedroom",
            client_specific=True,
        )

        self.assertEqual(
            gui.status_text.text,
            "Status: Client failed\nError Code 20.B",
        )

    def test_ok_status_does_not_display_error_code(self):
        for color in ("gray", "green", "orange"):
            with self.subTest(color=color):
                gui = self._status_gui()
                gui._set_status("Status: Working", color, error_code="OK")
                self.assertEqual(gui.status_text.text, "Status: Working")

    def test_pairing_code_segment_is_white_inside_colored_status(self):
        class Textbox:
            def __init__(self):
                self.calls = []

            def configure(self, **kwargs):
                self.calls.append(("configure", kwargs))

            def delete(self, start, end):
                self.calls.append(("delete", start, end))

            def insert(self, index, text, tags=None):
                self.calls.append(("insert", text, tags))

            def tag_config(self, name, **kwargs):
                self.calls.append(("tag", name, kwargs))

        textbox = Textbox()

        write_status_message(
            textbox,
            "Status: Identity recovered\nPairing code: ABCD-1234",
            "orange",
            white_text="ABCD-1234",
        )

        self.assertIn(("tag", "pairing_code", {"foreground": "white"}), textbox.calls)
        self.assertIn(("insert", "ABCD-1234", "pairing_code"), textbox.calls)

    def test_root_configuration_fits_action_buttons_and_remains_fixed(self):
        class Window:
            def __init__(self):
                self.title_value = None
                self.geometry_value = None
                self.resizable_value = None

            def title(self, value):
                self.title_value = value

            def geometry(self, value):
                self.geometry_value = value

            def resizable(self, width, height):
                self.resizable_value = (width, height)

        window = Window()

        configure_main_window(window)

        self.assertEqual(window.title_value, "Conduit 7.3.5")
        self.assertEqual(window.geometry_value, "400x650")
        self.assertEqual(window.resizable_value, (False, False))

    def test_portable_video_test_has_a_distinct_title(self):
        from unittest.mock import Mock
        window = Mock()
        with patch('app.gui.sys.frozen', True, create=True), patch(
                'app.gui.sys.executable', 'Conduit-Keyboard-Video.exe'):
            configure_main_window(window)
        window.title.assert_called_once_with("Conduit · Keyboard + Video Test")

    def test_saved_role_selects_the_matching_tab_and_invalid_values_do_nothing(self):
        class Tabs:
            def __init__(self):
                self.selected = []

            def set(self, name):
                self.selected.append(name)

        tabs = Tabs()
        restore_saved_role(tabs, "client")
        restore_saved_role(tabs, "server")
        restore_saved_role(tabs, None)

        self.assertEqual(tabs.selected, ["Client", "Server (Host)"])

    def test_saved_machines_keyed_by_mac_persist_without_ip(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserPreferences(Path(directory))
            saved = store.save_machine(
                "server",
                mac="b8-9a-2a-12-ad-9f",
                name="OldPC",
                port=28903,
                machine_id="windows:srv-1",
                fingerprint="aa" * 32,
            )
            self.assertEqual(saved["mac"], "B8:9A:2A:12:AD:9F")
            self.assertEqual(saved["name"], "OldPC")
            self.assertNotIn("ip", saved)

            # Same MAC with a renamed PC updates name in place without storing any IP.
            updated = store.save_machine(
                "server",
                mac="B8:9A:2A:12:AD:9F",
                name="ParthPC",
                port=28903,
            )
            servers = store.load_saved_machines("server")
            self.assertEqual(len(servers), 1)
            self.assertEqual(updated["name"], "ParthPC")
            self.assertNotIn("ip", updated)
            self.assertEqual(updated["machine_id"], "windows:srv-1")
            self.assertEqual(updated["fingerprint"], "aa" * 32)
            found = store.find_saved_machine("server", name="parthpc")
            self.assertEqual(found["mac"], "B8:9A:2A:12:AD:9F")
            self.assertNotIn("ip", found)

            # Switching adapters (new MAC) matches by machine_id instead of duplicating.
            store.save_machine(
                "server",
                mac="CC:F4:11:5F:82:FB",
                name="ParthPC",
                port=28903,
                machine_id="windows:srv-1",
            )
            servers = store.load_saved_machines("server")
            self.assertEqual(len(servers), 1)
            self.assertEqual(servers[0]["mac"], "CC:F4:11:5F:82:FB")
            self.assertNotIn("ip", servers[0])

            # Clients save separately without requiring a listening port.
            client_rec = store.save_machine(
                "client",
                mac="02:11:22:33:44:55",
                name="ParthSurface",
                machine_id="windows:cli-1",
            )
            self.assertIsNone(client_rec["port"])
            self.assertNotIn("ip", client_rec)
            self.assertEqual(len(store.load_saved_machines("client")), 1)
            self.assertTrue(store.remove_saved_machine("client", mac="02:11:22:33:44:55"))
            self.assertEqual(store.load_saved_machines("client"), [])

            with self.assertRaises(ValueError):
                store.save_machine("server", mac="00:00:00:00:00:00", name="X", port=28903)
            with self.assertRaises(ValueError):
                store.save_machine("server", mac="B8:9A:2A:12:AD:9F", name="X", port=None)

    def test_client_gui_saves_mac_only_and_shows_live_ip_only_while_connected(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            statuses = []
            gui = ConduitGUI.__new__(ConduitGUI)
            gui.preferences = UserPreferences(root)
            gui.known_hosts = []
            gui._saved_server_display_map = {}
            gui.client_ip_entry = ValueWidget("192.168.4.25")
            gui.client_port_entry = ValueWidget("28903")
            gui.client_resolved_ip_label = ConfigWidget()
            gui.client_connect_btn = Button()
            gui.client_disconnect_btn = Button()
            gui._set_status = lambda msg, color, **kwargs: statuses.append((msg, color))
            gui._hide_connection_toasts = lambda: None
            gui.ensure_visible = lambda: None
            gui.after_cancel = lambda _t: None

            source = SimpleNamespace(
                control_connected=False,
                disconnect=lambda: None,
                control_network=SimpleNamespace(
                    session_info={
                        "server_ip": "192.168.4.25",
                        "server_windows_name": "ParthPC",
                        "server_mac_address": "B8:9A:2A:12:AD:9F",
                        "server_machine_id": "windows:srv-1",
                        "server_fingerprint": "bb" * 32,
                    }
                ),
            )
            gui.client = source
            gui._handle_connect_result(source, True, None, "192.168.4.25", 28903)

            self.assertEqual(gui.client_ip_entry.get(), "ParthPC")
            self.assertEqual(gui.client_ip_entry.values["values"], ["ParthPC"])
            self.assertEqual(gui.client_resolved_ip_label.values["text"], "Connected IP: 192.168.4.25")
            self.assertIn("ParthPC (192.168.4.25:28903)", statuses[-1][0])
            prefs_text = (root / "preferences.json").read_text(encoding="utf-8")
            self.assertNotIn("192.168.4.25", prefs_text)
            self.assertNotIn("ip", gui.preferences.load_saved_machines("server")[0])

            # Renaming the machine updates the front-facing name automatically.
            source.control_network.session_info["server_windows_name"] = "ParthWorkstation"
            source.control_network.session_info["server_ip"] = "192.168.4.88"
            gui._handle_connect_result(source, True, None, "192.168.4.88", 28903)

            self.assertEqual(gui.client_ip_entry.get(), "ParthWorkstation")
            self.assertEqual(gui.client_ip_entry.values["values"], ["ParthWorkstation"])
            self.assertEqual(gui.client_resolved_ip_label.values["text"], "Connected IP: 192.168.4.88")
            self.assertNotIn("192.168.4.88", (root / "preferences.json").read_text(encoding="utf-8"))

            # Disconnecting hides the transient live IP and reverts to the saved MAC hint.
            gui.disconnect_client()
            self.assertEqual(gui.client_resolved_ip_label.values["text"], "MAC: B8:9A:2A:12:AD:9F")


if __name__ == "__main__":
    unittest.main()
