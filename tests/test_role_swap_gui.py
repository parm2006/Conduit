import gc
import json
import queue
import random
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import customtkinter as ctk

from app.crypto import IdentityStore
from app.display_topology import Display, DraftTopology, MachineDisplayGroup, NativeRect, PlacedMachine
from app.error_codes import OK, ROLE_SWAP_FAILED, ROLE_SWAP_UNAVAILABLE
from app.gui import ConduitGUI
from app.keyboard_navigation import _control, _visible_controls, _visual_order
from app.network import IncorrectPassword
from app.preferences import UserPreferences
from app.role_swap import (
    RoleSwapOutcome,
    build_swap_layout_plan,
    swap_layout_plan_to_message,
)
from app.topology_editor import TopologyEditorState
from app.trust import PeerTrustStore


class _MemoryProtector:
    def protect(self, data):
        return bytes(reversed(data))

    def unprotect(self, data):
        return bytes(reversed(data))


class _FakeButton:
    def __init__(self):
        self.packed = False
        self.state = "normal"

    def pack(self, **_kwargs):
        self.packed = True

    def pack_forget(self):
        self.packed = False

    def configure(self, **kwargs):
        if "state" in kwargs:
            self.state = kwargs["state"]


class _FakeEntry:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value

    def delete(self, _start, _end):
        self.value = ""

    def insert(self, _index, value):
        self.value = str(value)


class _FakeTabview:
    def __init__(self, current="Server (Host)"):
        self.current = current

    def set(self, label):
        self.current = label

    def get(self):
        return self.current


def _group(machine_id, name, rect=(0, 0, 1920, 1080)):
    return MachineDisplayGroup(
        machine_id=machine_id,
        windows_name=name,
        displays=(Display("d1", NativeRect(*rect), 100, 0, True),),
    )


_USED_PORT_BASES = set()


def _free_port_block():
    candidates = list(range(29100, 45000, 4))
    random.shuffle(candidates)
    for base in candidates:
        if base in _USED_PORT_BASES:
            continue
        sockets = []
        try:
            for offset in range(3):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.bind(("0.0.0.0", base + offset))
                sockets.append(s)
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.bind(("0.0.0.0", base + 3))
            udp.close()
            _USED_PORT_BASES.add(base)
            return base
        except OSError:
            continue
        finally:
            for s in sockets:
                s.close()
    raise RuntimeError("No free 4-port block found")


class RoleSwapGuiUnitTests(unittest.TestCase):
    def _bare_gui(self, prefs_dir):
        gui = ConduitGUI.__new__(ConduitGUI)
        gui.preferences = UserPreferences(prefs_dir)
        gui.server = None
        gui.client = None
        gui.server_start_btn = _FakeButton()
        gui.server_stop_btn = _FakeButton()
        gui.server_swap_btn = _FakeButton()
        gui.client_connect_btn = _FakeButton()
        gui.client_disconnect_btn = _FakeButton()
        gui.client_swap_btn = _FakeButton()
        gui.server_port_entry = _FakeEntry("28903")
        gui.server_password_entry = _FakeEntry("secret")
        gui.client_ip_entry = _FakeEntry("")
        gui.client_port_entry = _FakeEntry("28903")
        gui.client_password_entry = _FakeEntry("secret")
        gui.client_resolved_ip_label = SimpleNamespace(configure=lambda **kw: None)
        gui.tabview = _FakeTabview("Server (Host)")
        gui._configured_server_port = 28903
        gui._role_swap_in_progress = False
        gui._awaiting_client_swap_prepare = False
        gui._role_swap_token = None
        gui._pending_role_swap_layout = None
        gui._pending_role_swap_wait_timer = None
        gui._pending_role_swap_client_retry_timer = None
        gui._pending_client_swap_request_timer = None
        gui._swap_auto_applying = False
        gui._active_swap_client_target = None
        gui._close_started = False
        gui._server_stopping = False
        gui._is_reloading = False
        gui.statuses = []
        gui.after = lambda _delay, cb: cb() or "timer"
        gui.after_cancel = lambda _t: None
        gui.ensure_visible = lambda: None
        gui._hide_connection_toasts = lambda: None
        gui._stop_server_display_monitor = lambda: None
        gui._close_remote_view = lambda **_kw: None
        gui._set_status = lambda msg, color="gray", error_code="XX", **_kw: gui.statuses.append((msg, color, error_code))
        return gui

    def test_swap_button_visibility_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._bare_gui(tmp)
            # Idle
            gui._update_swap_buttons()
            self.assertFalse(gui.server_swap_btn.packed)
            self.assertFalse(gui.client_swap_btn.packed)

            # Server with 1 ready client
            gui.server = SimpleNamespace(one_to_one_session=lambda: SimpleNamespace(session_id="s1"))
            gui._update_swap_buttons()
            self.assertTrue(gui.server_swap_btn.packed)
            self.assertFalse(gui.client_swap_btn.packed)

            # Server swapping in progress -> hidden
            gui._role_swap_in_progress = True
            gui._update_swap_buttons()
            self.assertFalse(gui.server_swap_btn.packed)
            gui._role_swap_in_progress = False

            # Server with 2 clients -> hidden
            gui.server = SimpleNamespace(one_to_one_session=lambda: None)
            gui._update_swap_buttons()
            self.assertFalse(gui.server_swap_btn.packed)

            # Client available vs unavailable
            gui.server = None
            gui.client = SimpleNamespace(control_connected=True, role_swap_available=True)
            gui._update_swap_buttons()
            self.assertTrue(gui.client_swap_btn.packed)

            gui.client.role_swap_available = False
            gui._update_swap_buttons()
            self.assertFalse(gui.client_swap_btn.packed)

    def test_server_to_client_swap_switches_tab_and_does_not_persist_ip(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._bare_gui(tmp)
            session = SimpleNamespace(
                session_id="s1",
                peer_address="192.168.1.44",
                peer_mac="AA:BB:CC:DD:EE:02",
                windows_name="LaptopB",
                label="LaptopB",
                peer_identity="machine-b",
            )
            stopped = []
            server = SimpleNamespace(
                session_registry=SimpleNamespace(_password="secret", active_sessions=lambda: (session,)),
                one_to_one_session=lambda: session,
                stop=lambda: stopped.append(True),
                routing_suspended=False,
            )
            gui.server = server
            group_a = _group("machine-a", "PC-A")
            group_b = _group("machine-b", "LaptopB")
            active = DraftTopology("machine-a", (PlacedMachine(group_a, 0, 0), PlacedMachine(group_b, -1, 0))).validate().validated.activate(1)
            gui.topology_editor = SimpleNamespace(
                state=TopologyEditorState(active),
                set_action_mode=lambda _m: True,
                _render=lambda: None,
            )
            connect_calls = []
            gui._start_client_connection = lambda **kw: connect_calls.append(kw)
            gui._role_swap_in_progress = True
            gui._role_swap_token = "tok-1"
            outcome = RoleSwapOutcome(
                committed=True,
                swap_id="sw-1",
                accept={
                    "swap_id": "sw-1",
                    "server_port": 28910,
                    "server_fingerprint": "a" * 64,
                    "server_machine_id": "machine-b",
                    "server_windows_name": "LaptopB",
                    "server_mac_address": "AA:BB:CC:DD:EE:02",
                },
            )
            gui._finish_server_role_swap(
                server, "tok-1", "192.168.1.44", "AA:BB:CC:DD:EE:02", "LaptopB", "machine-b", "secret", outcome
            )
            self.assertEqual(stopped, [True])
            self.assertIsNone(gui.server)
            self.assertEqual(gui.tabview.get(), "Client")
            self.assertEqual(gui.client_port_entry.get(), "28910")
            self.assertEqual(len(connect_calls), 1)
            self.assertEqual(connect_calls[0]["direct_ip"], "192.168.1.44")
            self.assertEqual(connect_calls[0]["preapproved_fingerprint"], "a" * 64)
            self.assertTrue(connect_calls[0]["role_swap_connect"])
            # No raw IP persisted to preferences.json.
            if gui.preferences.path.exists():
                raw = json.loads(gui.preferences.path.read_text(encoding="utf-8"))
                self.assertNotIn("192.168.1.44", json.dumps(raw))
                self.assertNotIn("successful_hosts", raw)

    def test_client_to_server_swap_auto_applies_inverted_layout_without_daemon_toggle(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._bare_gui(tmp)
            group_a = _group("machine-a", "PC-A")
            group_b = _group("machine-b", "LaptopB")
            orig = DraftTopology("machine-a", (PlacedMachine(group_a, 0, 0), PlacedMachine(group_b, -1, 0))).validate().validated.activate(1)
            plan = build_swap_layout_plan(orig, new_server_id="machine-b", auto_apply=True)

            solo_b = DraftTopology("machine-b", (PlacedMachine(group_b, 0, 0),)).validate().validated.activate(0)
            state = TopologyEditorState(solo_b)
            applied = []
            editor = SimpleNamespace(
                state=state,
                set_client_color=lambda *_a: True,
                set_action_mode=lambda _m: True,
                _render=lambda: None,
                apply_current_draft=lambda: applied.append(state.draft),
            )
            gui.topology_editor = editor
            daemon_toggles = []
            gui.toggle_daemon_mode = lambda: daemon_toggles.append(True)
            gui._sync_remote_primary = lambda _c: None
            gui.display_warning_toast = SimpleNamespace(show_background_mode=lambda: daemon_toggles.append("toast"))

            session = SimpleNamespace(session_id="s-new", peer_identity="machine-a", color="#3B82F6", replacement_color=None)
            server = SimpleNamespace(
                server_machine_id="machine-b",
                control_connected=True,
                session_registry=SimpleNamespace(
                    get=lambda _sid: session,
                    active_sessions=lambda: (session,),
                    ready_sessions=lambda: (session,),
                ),
                control_network=SimpleNamespace(send_message=lambda *_a, **_kw: True),
                _broadcast_role_swap_availability=lambda: True,
            )
            gui.server = server
            gui._role_swap_in_progress = True
            gui._role_swap_token = "tok-2"
            gui._pending_role_swap_layout = {
                "layout_plan": plan,
                "expected_client_id": "machine-a",
                "expected_client_name": "PC-A",
                "token": "tok-2",
            }
            from app.windows_displays import display_group_to_message

            with patch("app.gui.WindowsDisplayDiscovery") as disc:
                disc.return_value.discover.return_value = group_b
                gui._on_server_display_inventory(
                    server,
                    {"session_id": "s-new", "inventory": display_group_to_message(group_a)},
                )
            self.assertEqual(len(applied), 1)
            by_id = {m.group.machine_id: (m.x, m.y) for m in applied[0].machines}
            self.assertEqual(by_id, {"machine-b": (0, 0), "machine-a": (1, 0)})
            self.assertTrue(gui._swap_auto_applying)

            candidate = applied[0].validate().validated.activate(1)
            gui._finish_topology_apply(server, candidate, True)
            self.assertFalse(gui._swap_auto_applying)
            self.assertFalse(gui._role_swap_in_progress)
            self.assertEqual(daemon_toggles, [])
            self.assertEqual(gui.statuses[-1][2], OK)

    def test_client_to_server_swap_draft_only_places_inverted_layout_without_auto_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._bare_gui(tmp)
            group_a = _group("machine-a", "PC-A")
            group_b = _group("machine-b", "LaptopB")
            orig = DraftTopology("machine-a", (PlacedMachine(group_a, 0, 0), PlacedMachine(group_b, -1, 0))).validate().validated.activate(1)
            plan = build_swap_layout_plan(orig, new_server_id="machine-b", auto_apply=False)

            solo_b = DraftTopology("machine-b", (PlacedMachine(group_b, 0, 0),)).validate().validated.activate(0)
            state = TopologyEditorState(solo_b)
            applied = []
            sent_messages = []
            editor = SimpleNamespace(
                state=state,
                set_client_color=lambda *_a: True,
                set_action_mode=lambda _m: True,
                _render=lambda: None,
                apply_current_draft=lambda: applied.append(state.draft),
            )
            gui.topology_editor = editor
            daemon_toggles = []
            gui.toggle_daemon_mode = lambda: daemon_toggles.append(True)

            session = SimpleNamespace(session_id="s-new", peer_identity="machine-a", color="#3B82F6", replacement_color=None)
            server = SimpleNamespace(
                server_machine_id="machine-b",
                control_connected=True,
                session_registry=SimpleNamespace(
                    get=lambda _sid: session,
                    active_sessions=lambda: (session,),
                    ready_sessions=lambda: (session,),
                ),
                control_network=SimpleNamespace(
                    send_message=lambda message, **kw: sent_messages.append((message, kw)) or True
                ),
                _broadcast_role_swap_availability=lambda: True,
            )
            gui.server = server
            gui._role_swap_in_progress = True
            gui._role_swap_token = "tok-draft"
            gui._pending_role_swap_layout = {
                "layout_plan": plan,
                "expected_client_id": "machine-a",
                "expected_client_name": "PC-A",
                "token": "tok-draft",
            }
            from app.windows_displays import display_group_to_message

            with patch("app.gui.WindowsDisplayDiscovery") as disc:
                disc.return_value.discover.return_value = group_b
                gui._on_server_display_inventory(
                    server,
                    {"session_id": "s-new", "inventory": display_group_to_message(group_a)},
                )
            self.assertEqual(applied, [])
            self.assertEqual(daemon_toggles, [])
            draft_by_id = {m.group.machine_id: (m.x, m.y) for m in state.draft.machines}
            self.assertEqual(draft_by_id, {"machine-b": (0, 0), "machine-a": (1, 0)})
            self.assertEqual(len(state.active.machines), 1)
            self.assertFalse(gui._role_swap_in_progress)
            self.assertFalse(gui._swap_auto_applying)
            self.assertTrue(any(msg.get("type") == "topology_identify" for msg, _kw in sent_messages))
            self.assertEqual(gui.statuses[-1][2], OK)
            self.assertIn("Press Apply", gui.statuses[-1][0])

    def test_fatal_client_swap_connect_error_and_server_wait_timeout_recover(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._bare_gui(tmp)
            gui._role_swap_in_progress = True
            gui._role_swap_token = "tok-f"
            gui._active_swap_client_target = {
                "token": "tok-f",
                "direct_ip": "127.0.0.1",
                "mac": None,
                "name": "Peer",
                "machine_id": "m2",
                "port": 28910,
                "password": "secret",
                "fingerprint": "a" * 64,
                "attempt": 1,
                "deadline": time.monotonic() + 10.0,
            }
            bad_client = SimpleNamespace(
                windows_name="Peer",
                control_network=SimpleNamespace(last_error=IncorrectPassword("bad pw")),
            )
            gui.client = bad_client
            gui._handle_connect_result(bad_client, False, "bad pw", "127.0.0.1", 28910)
            self.assertFalse(gui._role_swap_in_progress)
            self.assertTrue(gui.client_connect_btn.packed)
            self.assertEqual(gui.statuses[-1][2], ROLE_SWAP_FAILED)

            # Server wait timeout recovery.
            gui._role_swap_in_progress = True
            gui._role_swap_token = "tok-w"
            gui._expire_server_swap_wait("tok-w")
            self.assertFalse(gui._role_swap_in_progress)
            self.assertEqual(gui.statuses[-1][2], ROLE_SWAP_FAILED)

            # Idle swap_roles reports unavailable.
            gui.server = None
            gui.client = None
            self.assertFalse(gui.swap_roles())
            self.assertEqual(gui.statuses[-1][2], ROLE_SWAP_UNAVAILABLE)

    def test_live_tk_layout_geometry_and_keyboard_traversal_with_swap_buttons(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("app.gui.UserPreferences", return_value=UserPreferences(tmp)),
                patch("app.gui.GlobalHotkeyMonitor"),
                patch("app.gui.FirewallOnboarding") as fw,
                patch("app.gui.WindowsDisplayDiscovery") as disc,
                patch("app.gui.windows_machine_id", return_value="machine-a"),
            ):
                fw.return_value.inspection = SimpleNamespace(state=None, detail="")
                fw.return_value.refresh = lambda _p: None
                disc.return_value.discover.return_value = _group("machine-a", "PC-A")
                with (
                    patch("app.update_panel.check_for_updates", return_value=None),
                    patch("app.gui.ConduitGUI._refresh_firewall_status"),
                ):
                    root = ConduitGUI()
                try:
                    root.update()
                    root.after(150, root.quit)
                    root.mainloop()
                    self.assertTrue(root.geometry().startswith("400x650"))
                    root.tabview.set("Server (Host)")
                    root.server = SimpleNamespace(one_to_one_session=lambda: SimpleNamespace(session_id="s1"))
                    root.server_start_btn.pack_forget()
                    root.server_stop_btn.pack(side="left", padx=4)
                    root._update_swap_buttons()
                    root.update()
                    root.after(150, root.quit)
                    root.mainloop()
                    self.assertTrue(root.server_swap_btn.winfo_ismapped())
                    self.assertTrue(root.remote_mode_toggle.winfo_ismapped())
                    server_controls = _visual_order(_visible_controls(root))
                    self.assertIn(root.server_stop_btn, server_controls)
                    self.assertIn(root.server_swap_btn, server_controls)
                    self.assertIn(root.remote_mode_toggle, server_controls)

                    root.tabview.set("Client")
                    root.server = None
                    root.client = SimpleNamespace(control_connected=True, role_swap_available=True)
                    root.client_connect_btn.pack_forget()
                    root.client_disconnect_btn.pack(side="left", padx=4)
                    root._update_swap_buttons()
                    root.update()
                    root.after(150, root.quit)
                    root.mainloop()
                    self.assertTrue(root.client_swap_btn.winfo_ismapped())
                    client_controls = _visual_order(_visible_controls(root))
                    self.assertIn(root.client_disconnect_btn, client_controls)
                    self.assertIn(root.client_swap_btn, client_controls)

                    # Keyboard Tab traversal lands cleanly on Swap button.
                    root.focus_force()
                    root.client_password_entry._entry.focus_set()
                    root.update()
                    root.client_password_entry._entry.event_generate("<Tab>")
                    root.update()
                    self.assertIs(_control(root.focus_get()), root.client_disconnect_btn)
                    root.focus_get().event_generate("<Tab>")
                    root.update()
                    self.assertIs(_control(root.focus_get()), root.client_swap_btn)
                finally:
                    for token in root.tk.call("after", "info"):
                        root.tk.call("after", "cancel", token)
                    root.destroy()
                    root = None
                    gc.collect()


class _HeadlessSwapGuiHarness(ConduitGUI):
    """Lightweight ConduitGUI driver with a thread-safe after() pump for loopback tests."""

    def __init__(self, tmp_root, identity, machine_id, name, port, password="secret"):
        self.root = Path(tmp_root) / name
        self.identity = identity
        self.machine_id = machine_id
        self.windows_name = name
        self.protector = _MemoryProtector()
        self.trust_store = PeerTrustStore(self.root / "peers", protector=self.protector)
        self.preferences = UserPreferences(self.root)
        self.queue = queue.Queue()
        self._timers_lock = threading.Lock()
        self._timers = []
        self._timer_seq = 0
        self.server = None
        self.client = None
        self.overlay = object()
        self.overlay_active = False
        self.remote_view = None
        self.firewall_onboarding = None
        self._firewall_start_warning = None
        self.server_start_btn = _FakeButton()
        self.server_stop_btn = _FakeButton()
        self.server_swap_btn = _FakeButton()
        self.client_connect_btn = _FakeButton()
        self.client_disconnect_btn = _FakeButton()
        self.client_swap_btn = _FakeButton()
        self.server_port_entry = _FakeEntry(str(port))
        self.server_password_entry = _FakeEntry(password)
        self.client_ip_entry = _FakeEntry("127.0.0.1")
        self.client_port_entry = _FakeEntry(str(port))
        self.client_password_entry = _FakeEntry(password)
        self.client_resolved_ip_label = SimpleNamespace(configure=lambda **kw: None)
        self.tabview = _FakeTabview("Server (Host)")
        self.topology_toast = SimpleNamespace(show=lambda *a, **kw: None, hide=lambda: None)
        self.display_warning_toast = SimpleNamespace(
            show=lambda *a, **kw: None,
            show_connection_lost=lambda *a, **kw: None,
            show_background_mode=lambda: None,
            hide=lambda: None,
        )
        self._configured_server_port = port
        self._role_swap_in_progress = False
        self._awaiting_client_swap_prepare = False
        self._role_swap_token = None
        self._pending_role_swap_layout = None
        self._pending_role_swap_wait_timer = None
        self._pending_role_swap_client_retry_timer = None
        self._pending_client_swap_request_timer = None
        self._swap_auto_applying = False
        self._active_swap_client_target = None
        self._client_auto_reconnect_target = None
        self._client_auto_reconnect_timer = None
        self._client_auto_reconnect_attempt = 0
        self._client_auto_reconnecting = False
        self._auto_restore_topology_snapshot = None
        self._auto_restore_machine_ids = set()
        self._auto_restore_warning_timer = None
        self._auto_restoring_topology = False
        self._close_started = False
        self._server_stopping = False
        self._is_reloading = False
        self._intentional_disconnect_session_ids = set()
        self._saved_server_display_map = {}
        self.local_group = _group(machine_id, name)
        active = DraftTopology(machine_id, (PlacedMachine(self.local_group, 0, 0),)).validate().validated.activate(0)
        self.state = TopologyEditorState(active)
        gui_ref = self

        class _HeadlessEditor:
            def __init__(self, st):
                self.state = st

            def add_client(self, g):
                return self.state.add_client(g)

            def remove_client(self, mid):
                return self.state.remove_client(mid)

            def remove_clients_from_draft(self):
                self.state.remove_clients_from_draft()

            def refresh_machine(self, g):
                return self.state.refresh_machine(g)

            def set_client_color(self, mid, col):
                return self.state.set_client_color(mid, col)

            def set_action_mode(self, _m):
                return True

            def cancel_edits(self):
                self.state.cancel()

            def _render(self):
                pass

            def apply_current_draft(self):
                res = self.state.draft.validate()
                cand = res.validated.activate(self.state.active.version + 1)
                gui_ref._on_topology_apply(res, cand)

        self.topology_editor = _HeadlessEditor(self.state)
        self.statuses = []

    def after(self, delay_ms, callback):
        with self._timers_lock:
            self._timer_seq += 1
            token = f"t{self._timer_seq}"
            self._timers.append((time.monotonic() + delay_ms / 1000.0, token, callback))
            return token

    def after_cancel(self, token):
        with self._timers_lock:
            self._timers = [item for item in self._timers if item[1] != token]

    def pump(self):
        now = time.monotonic()
        with self._timers_lock:
            due = [item for item in self._timers if item[0] <= now]
            self._timers = [item for item in self._timers if item[0] > now]
        for _at, _tok, cb in due:
            cb()

    def winfo_screenwidth(self):
        return 1920

    def winfo_screenheight(self):
        return 1080

    def _set_status(self, message, color="gray", error_code="XX", **_kw):
        self.statuses.append((message, color, error_code))

    def ensure_visible(self):
        pass

    def toggle_daemon_mode(self):
        pass

    def _start_server_display_monitor(self, _source):
        return True

    def _stop_server_display_monitor(self):
        pass

    def _approve_fingerprint(self, _fp, _peer):
        return True

    def _on_transfer_status(self, _status):
        pass

    def _on_emergency_exit_global(self):
        pass

    def _sync_remote_primary(self, _topo):
        pass

    def _load_local_identity(self):
        return self.identity

    def _peer_trust_store(self):
        return self.trust_store


class RoleSwapLoopbackGuiTests(unittest.TestCase):
    def test_two_gui_loopback_swap_and_swap_back_preserves_layout(self):
        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prot = _MemoryProtector()
            id_a = IdentityStore(root / "id_a", legacy_root=False, protector=prot).load_or_create()
            id_b = IdentityStore(root / "id_b", legacy_root=False, protector=prot).load_or_create()
            port = _free_port_block()
            gui_a = _HeadlessSwapGuiHarness(root, id_a, "machine-a", "PC-A", port)
            gui_b = _HeadlessSwapGuiHarness(root, id_b, "machine-b", "PC-B", port)

            def pump_until(pred, timeout=10.0):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    gui_a.pump()
                    gui_b.pump()
                    if pred():
                        return True
                    time.sleep(0.01)
                return bool(pred())

            # Patch shared factories dynamically based on active identity/machine_id during setup.
            def make_server_start(gui):
                def _start(p, pw, **kw):
                    with (
                        patch("app.server.load_identity", return_value=gui.identity),
                        patch("app.server.windows_machine_id", return_value=gui.machine_id),
                        patch("app.network.windows_machine_id", return_value=gui.machine_id),
                        patch("app.server.socket.gethostname", return_value=gui.windows_name),
                        patch("app.gui.socket.gethostname", return_value=gui.windows_name),
                        patch("app.gui.WindowsDisplayDiscovery") as disc,
                        patch("app.server.BrowserHandoffDesktop.start", return_value=None),
                        patch("app.server.GlobalHotkeyMonitor.start", return_value=None),
                        patch("app.server.ClipboardHandler.start", return_value=None),
                        patch("app.server.WindowsPasteHotkeyMonitor.start", return_value=None),
                        patch("app.gui.certificate_fingerprint", return_value=gui.identity.fingerprint),
                    ):
                        disc.return_value.discover.return_value = gui.local_group
                        ConduitGUI._start_server_after_firewall(gui, p, pw, **kw)
                    if gui.server is not None:
                        gui.server.input_handler.start_edge_detection = lambda: None
                        gui.server.input_handler.start_keyboard_capture = lambda: None
                        gui.server.input_handler.stop_keyboard_capture = lambda: None
                        gui.server.input_handler.stop = lambda: None
                return _start

            def make_client_start(gui):
                def _start(**kw):
                    with (
                        patch("app.client.windows_machine_id", return_value=gui.machine_id),
                        patch("app.network.windows_machine_id", return_value=gui.machine_id),
                        patch("app.client.socket.gethostname", return_value=gui.windows_name),
                        patch("app.client.PeerTrustStore", return_value=gui.trust_store),
                        patch("app.client.BrowserHandoffDesktop.start", return_value=None),
                        patch("app.client.GlobalHotkeyMonitor.start", return_value=None),
                        patch("app.client.ClipboardHandler.start", return_value=None),
                        patch("app.client.WindowsPasteHotkeyMonitor.start", return_value=None),
                        patch("app.client.WindowsDisplayDiscovery") as disc,
                        patch("app.client.DisplayChangeMonitor.start", return_value=True),
                    ):
                        disc.return_value.discover.return_value = gui.local_group
                        ConduitGUI._start_client_connection(gui, **kw)
                    if gui.client is not None:
                        gui.client.input_handler.inject_position = lambda x, y: (x, y)
                        gui.client.input_handler.release_all_injected_input = lambda: True
                return _start

            gui_a._start_server_after_firewall = make_server_start(gui_a)
            gui_b._start_server_after_firewall = make_server_start(gui_b)
            gui_a._start_client_connection = make_client_start(gui_a)
            gui_b._start_client_connection = make_client_start(gui_b)

            try:
                # Initial connection: A = Server, B = Client.
                gui_a.start_server()
                gui_b._start_client_connection(target_text="127.0.0.1", port=port, password="secret")
                self.assertTrue(pump_until(lambda: gui_a.server_swap_btn.packed and gui_b.client_swap_btn.packed))

                # Place B at (-1, 0) relative to A (0, 0) and apply.
                gui_a.topology_editor.state.move_machine("machine-b", -1, 0)
                gui_a.topology_editor.apply_current_draft()
                self.assertTrue(pump_until(lambda: len(gui_a.topology_editor.state.active.machines) == 2 and not gui_a.server.routing_suspended))

                # Swap 1 (initiated from Server A): B becomes Server (0,0), A becomes Client (+1,0)!
                with (
                    patch("app.gui.WindowsDisplayDiscovery") as disc_swap,
                    patch("app.gui.socket.gethostname", return_value="PC-B"),
                ):
                    disc_swap.return_value.discover.side_effect = lambda mid, _name: gui_a.local_group if mid == "machine-a" else gui_b.local_group
                    self.assertTrue(gui_a.swap_roles())
                    self.assertTrue(
                        pump_until(
                            lambda: gui_b.server is not None
                            and gui_a.client is not None
                            and gui_b.server_swap_btn.packed
                            and gui_a.client_swap_btn.packed
                            and len(gui_b.topology_editor.state.active.machines) == 2,
                            timeout=16.0,
                        ),
                        msg=f"A={gui_a.statuses[-6:]} B={gui_b.statuses[-6:]}",
                    )
                by_id_after_1 = {m.group.machine_id: (m.x, m.y) for m in gui_b.topology_editor.state.active.machines}
                self.assertEqual(gui_b.topology_editor.state.active.server_id, "machine-b")
                self.assertEqual(by_id_after_1, {"machine-b": (0, 0), "machine-a": (1, 0)})

                # Swap 2 (initiated from Client A!): A becomes Server (0,0), B becomes Client (-1,0)!
                with (
                    patch("app.gui.WindowsDisplayDiscovery") as disc_swap2,
                    patch("app.gui.socket.gethostname", return_value="PC-A"),
                ):
                    disc_swap2.return_value.discover.side_effect = lambda mid, _name: gui_a.local_group if mid == "machine-a" else gui_b.local_group
                    self.assertTrue(gui_a.swap_roles())
                    self.assertTrue(
                        pump_until(
                            lambda: gui_a.server is not None
                            and gui_b.client is not None
                            and gui_a.server_swap_btn.packed
                            and gui_b.client_swap_btn.packed
                            and len(gui_a.topology_editor.state.active.machines) == 2,
                            timeout=16.0,
                        ),
                        msg=f"A={gui_a.statuses[-6:]} B={gui_b.statuses[-6:]}",
                    )
                by_id_after_2 = {m.group.machine_id: (m.x, m.y) for m in gui_a.topology_editor.state.active.machines}
                self.assertEqual(gui_a.topology_editor.state.active.server_id, "machine-a")
                self.assertEqual(by_id_after_2, {"machine-a": (0, 0), "machine-b": (-1, 0)})
                for g in (gui_a, gui_b):
                    if g.preferences.path.exists():
                        raw_text = g.preferences.path.read_text(encoding="utf-8")
                        self.assertNotIn("127.0.0.1", raw_text)
                        self.assertNotIn("successful_hosts", json.loads(raw_text))
            finally:
                for g in (gui_a, gui_b):
                    if g.server is not None:
                        try:
                            g.server.stop()
                        except Exception:
                            pass
                    if g.client is not None:
                        try:
                            g.client.disconnect()
                        except Exception:
                            pass

    def test_second_client_joining_hides_swap_button_on_server_and_clients_and_reappears_on_leave(self):
        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prot = _MemoryProtector()
            id_a = IdentityStore(root / "id_a", legacy_root=False, protector=prot).load_or_create()
            id_b = IdentityStore(root / "id_b", legacy_root=False, protector=prot).load_or_create()
            id_c = IdentityStore(root / "id_c", legacy_root=False, protector=prot).load_or_create()
            port = _free_port_block()
            gui_a = _HeadlessSwapGuiHarness(root, id_a, "machine-a", "PC-A", port)
            gui_b = _HeadlessSwapGuiHarness(root, id_b, "machine-b", "PC-B", port)
            gui_c = _HeadlessSwapGuiHarness(root, id_c, "machine-c", "PC-C", port)

            def pump_until(pred, timeout=10.0):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    gui_a.pump()
                    gui_b.pump()
                    gui_c.pump()
                    if pred():
                        return True
                    time.sleep(0.01)
                return bool(pred())

            def make_server_start(gui):
                def _start(p, pw, **kw):
                    with (
                        patch("app.server.load_identity", return_value=gui.identity),
                        patch("app.server.windows_machine_id", return_value=gui.machine_id),
                        patch("app.network.windows_machine_id", return_value=gui.machine_id),
                        patch("app.server.socket.gethostname", return_value=gui.windows_name),
                        patch("app.gui.socket.gethostname", return_value=gui.windows_name),
                        patch("app.gui.WindowsDisplayDiscovery") as disc,
                        patch("app.server.BrowserHandoffDesktop.start", return_value=None),
                        patch("app.server.GlobalHotkeyMonitor.start", return_value=None),
                        patch("app.server.ClipboardHandler.start", return_value=None),
                        patch("app.server.WindowsPasteHotkeyMonitor.start", return_value=None),
                        patch("app.gui.certificate_fingerprint", return_value=gui.identity.fingerprint),
                    ):
                        disc.return_value.discover.return_value = gui.local_group
                        ConduitGUI._start_server_after_firewall(gui, p, pw, **kw)
                    if gui.server is not None:
                        gui.server.input_handler.start_edge_detection = lambda: None
                        gui.server.input_handler.start_keyboard_capture = lambda: None
                        gui.server.input_handler.stop_keyboard_capture = lambda: None
                        gui.server.input_handler.stop = lambda: None
                return _start

            def make_client_start(gui):
                def _start(**kw):
                    with (
                        patch("app.client.windows_machine_id", return_value=gui.machine_id),
                        patch("app.network.windows_machine_id", return_value=gui.machine_id),
                        patch("app.client.socket.gethostname", return_value=gui.windows_name),
                        patch("app.client.PeerTrustStore", return_value=gui.trust_store),
                        patch("app.client.BrowserHandoffDesktop.start", return_value=None),
                        patch("app.client.GlobalHotkeyMonitor.start", return_value=None),
                        patch("app.client.ClipboardHandler.start", return_value=None),
                        patch("app.client.WindowsPasteHotkeyMonitor.start", return_value=None),
                        patch("app.client.WindowsDisplayDiscovery") as disc,
                        patch("app.client.DisplayChangeMonitor.start", return_value=True),
                    ):
                        disc.return_value.discover.return_value = gui.local_group
                        ConduitGUI._start_client_connection(gui, **kw)
                    if gui.client is not None:
                        gui.client.input_handler.inject_position = lambda x, y: (x, y)
                        gui.client.input_handler.release_all_injected_input = lambda: True
                return _start

            gui_a._start_server_after_firewall = make_server_start(gui_a)
            gui_b._start_client_connection = make_client_start(gui_b)
            gui_c._start_client_connection = make_client_start(gui_c)

            try:
                gui_a.start_server()
                gui_b._start_client_connection(target_text="127.0.0.1", port=port, password="secret")
                self.assertTrue(
                    pump_until(lambda: gui_a.server_swap_btn.packed and gui_b.client_swap_btn.packed),
                    msg=f"1-to-1 failed: A={gui_a.statuses[-4:]} B={gui_b.statuses[-4:]}",
                )

                # Connecting a second client hides Swap on Server and both Clients.
                gui_c._start_client_connection(target_text="127.0.0.1", port=port, password="secret")
                self.assertTrue(
                    pump_until(
                        lambda: gui_c.client is not None
                        and gui_c.client.control_connected
                        and not gui_a.server_swap_btn.packed
                        and not gui_b.client_swap_btn.packed
                        and not gui_c.client_swap_btn.packed
                        and len(gui_a.server.session_registry.ready_sessions()) == 2
                    ),
                    msg=f"2-client hide failed: A={gui_a.statuses[-4:]} B={gui_b.statuses[-4:]} C={gui_c.statuses[-4:]}",
                )

                self.assertFalse(gui_a.swap_roles())
                self.assertEqual(gui_a.statuses[-1][2], ROLE_SWAP_UNAVAILABLE)
                self.assertFalse(gui_b.swap_roles())
                self.assertEqual(gui_b.statuses[-1][2], ROLE_SWAP_UNAVAILABLE)

                # Disconnecting the second client restores 1-to-1 Swap visibility.
                gui_c.client.disconnect()
                gui_c.client = None
                self.assertTrue(
                    pump_until(
                        lambda: gui_a.server_swap_btn.packed
                        and gui_b.client_swap_btn.packed
                        and len(gui_a.server.session_registry.ready_sessions()) == 1
                    ),
                    msg=f"restore 1-to-1 failed: A={gui_a.statuses[-4:]} B={gui_b.statuses[-4:]}",
                )
            finally:
                for g in (gui_a, gui_b, gui_c):
                    if g.server is not None:
                        try:
                            g.server.stop()
                        except Exception:
                            pass
                    if g.client is not None:
                        try:
                            g.client.disconnect()
                        except Exception:
                            pass


if __name__ == "__main__":
    unittest.main()
