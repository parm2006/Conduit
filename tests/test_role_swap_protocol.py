import random
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.client import ConduitClient
from app.crypto import IdentityStore
from app.display_topology import Display, DraftTopology, MachineDisplayGroup, NativeRect, PlacedMachine
from app.network import NetworkClient, PeerIdentityChanged
from app.role_swap import (
    build_swap_layout_plan,
    swap_layout_plan_to_message,
    verify_swap_peer_trust,
)
from app.server import ConduitServer
from app.trust import PeerTrustStore


class _MemoryProtector:
    def protect(self, data):
        return bytes(reversed(data))

    def unprotect(self, data):
        return bytes(reversed(data))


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


def _wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _group(machine_id, name):
    return MachineDisplayGroup(
        machine_id=machine_id,
        windows_name=name,
        displays=(Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),),
    )


def _connect_client(client, host, port, timeout=5.0):
    done = threading.Event()
    result = {}

    def cb(ok, err):
        result["ok"] = ok
        result["err"] = err
        done.set()

    client.connect(host, port, cb)
    if not done.wait(timeout):
        raise TimeoutError(f"client connect timed out on port {port}")
    return result["ok"], result["err"]


class RoleSwapProtocolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.protector = _MemoryProtector()
        self.id_a = IdentityStore(root / "id_a", legacy_root=False, protector=self.protector).load_or_create()
        self.id_b = IdentityStore(root / "id_b", legacy_root=False, protector=self.protector).load_or_create()
        self.trust_a = PeerTrustStore(root / "trust_a", protector=self.protector)
        self.trust_b = PeerTrustStore(root / "trust_b", protector=self.protector)
        self.servers = []
        self.clients = []

    def tearDown(self):
        for c in self.clients:
            try:
                c.disconnect()
            except Exception:
                pass
        for s in self.servers:
            try:
                s.stop()
            except Exception:
                pass
        self._tmp.cleanup()

    def _make_server(self, identity, machine_id, name, port, password="secret", **kwargs):
        with (
            patch("app.server.load_identity", return_value=identity),
            patch("app.server.windows_machine_id", return_value=machine_id),
            patch("app.server.socket.gethostname", return_value=name),
            patch("app.server.BrowserHandoffDesktop.start", return_value=None),
            patch("app.server.GlobalHotkeyMonitor.start", return_value=None),
            patch("app.server.ClipboardHandler.start", return_value=None),
            patch("app.server.WindowsPasteHotkeyMonitor.start", return_value=None),
        ):
            srv = ConduitServer(password, port=port, **kwargs)
        # Keep headless tests free of OS hooks/clipboard side effects.
        srv.browser_handoff_desktop.start = lambda: None
        srv.browser_move_observer.start = lambda: None
        srv.global_hotkey_monitor.start = lambda: None
        srv.clipboard.start = lambda: None
        srv.hotkey_monitor.start = lambda: None
        srv.input_handler.start_edge_detection = lambda: None
        srv.input_handler.start_keyboard_capture = lambda: None
        srv.input_handler.stop_keyboard_capture = lambda: None
        srv.input_handler.stop = lambda: None
        self.servers.append(srv)
        return srv

    def _make_client(self, identity, machine_id, name, trust_store, password="secret", **kwargs):
        with (
            patch("app.client.windows_machine_id", return_value=machine_id),
            patch("app.client.socket.gethostname", return_value=name),
        ):
            cli = ConduitClient(password, trust_store=trust_store, **kwargs)
        cli.browser_handoff_desktop.start = lambda: None
        cli.browser_move_observer.start = lambda: None
        cli.global_hotkey_monitor.start = lambda: None
        cli.clipboard.start = lambda: None
        cli.hotkey_monitor.start = lambda: None
        cli.display_monitor.start = lambda *_a, **_kw: None
        cli.send_display_inventory = lambda *_a, **_kw: True
        cli.input_handler.inject_position = lambda x, y: (x, y)
        cli.input_handler.release_all_injected_input = lambda: True
        self.clients.append(cli)
        return cli

    def test_availability_tracks_one_to_one_and_rejects_request_with_two_clients(self):
        port = _free_port_block()
        avail_events = []
        srv = self._make_server(
            self.id_a, "machine-a", "PC-A", port,
            on_role_swap_availability_changed=avail_events.append,
        )
        self.assertTrue(srv.start())

        c1 = self._make_client(
            self.id_b, "machine-b", "PC-B", self.trust_b,
            fingerprint_approval=lambda fp, peer: True,
        )
        ok, err = _connect_client(c1, "127.0.0.1", port)
        self.assertTrue(ok, err)
        self.assertTrue(_wait_until(lambda: c1.role_swap_available))
        self.assertIsNotNone(srv.one_to_one_session())

        c2 = self._make_client(
            self.id_b, "machine-c", "PC-C", PeerTrustStore(Path(self._tmp.name) / "trust_c", protector=self.protector),
            fingerprint_approval=lambda fp, peer: True,
        )
        ok, err = _connect_client(c2, "127.0.0.1", port)
        self.assertTrue(ok, err)
        self.assertTrue(_wait_until(lambda: not c1.role_swap_available and not c2.role_swap_available))
        self.assertIsNone(srv.one_to_one_session())

        rejected = []
        c1.on_role_swap_rejected = rejected.append
        self.assertTrue(c1.control_network.send_message({"type": "role_swap_request"}))
        self.assertTrue(_wait_until(lambda: rejected == ["not_one_to_one"]))

        c2.disconnect()
        self.assertTrue(_wait_until(lambda: c1.role_swap_available))
        self.assertIsNotNone(srv.one_to_one_session())

    def test_full_swap_and_swap_back_over_real_tls_with_preapproved_fingerprint(self):
        port1 = _free_port_block()
        port2 = _free_port_block()
        srv_a = self._make_server(self.id_a, "machine-a", "PC-A", port1)
        self.assertTrue(srv_a.start())

        cli_b = self._make_client(
            self.id_b, "machine-b", "PC-B", self.trust_b,
            fingerprint_approval=lambda fp, peer: True,
        )
        ok, err = _connect_client(cli_b, "127.0.0.1", port1)
        self.assertTrue(ok, err)
        self.assertTrue(_wait_until(lambda: cli_b.role_swap_available))
        # Mark client active as if cursor is currently on B.
        cli_b.is_active = True

        group_a = _group("machine-a", "PC-A")
        group_b = _group("machine-b", "PC-B")
        topo = DraftTopology("machine-a", (PlacedMachine(group_a, 0, 0), PlacedMachine(group_b, -1, 0))).validate().validated.activate(1)
        layout_msg = swap_layout_plan_to_message(build_swap_layout_plan(topo, new_server_id="machine-b", auto_apply=True))

        committed_b = []
        cli_b.on_role_swap_prepare = lambda _p: {
            "accepted": True,
            "server_port": port2,
            "server_fingerprint": self.id_b.fingerprint,
            "server_mac_address": None,
        }
        cli_b.on_role_swap_commit = committed_b.append

        outcome_a = []
        done_a = threading.Event()
        sole_a = srv_a.one_to_one_session()
        self.assertIsNotNone(sole_a)
        self.assertTrue(srv_a.initiate_role_swap(
            session_id=sole_a.session_id,
            layout_payload=layout_msg,
            validate_accept=lambda acc: verify_swap_peer_trust(
                self.trust_a,
                host=sole_a.peer_address,
                port=acc["server_port"],
                expected_fingerprint=acc["server_fingerprint"],
                mac=acc.get("server_mac_address"),
            ),
            on_complete=lambda o: (outcome_a.append(o), done_a.set()),
        ))
        self.assertTrue(done_a.wait(5.0))
        self.assertTrue(outcome_a[0].committed)
        self.assertTrue(_wait_until(lambda: len(committed_b) == 1))
        # Remote cursor activity must be released cleanly during pause.
        self.assertFalse(cli_b.is_active)
        self.assertEqual(committed_b[0]["layout_plan"].new_client_placement, (1, 0))

        # Tear down A->B roles and bring up B as Server, A as Client using preapproved fingerprint (no pairing prompt!).
        srv_a.stop()
        cli_b.disconnect()
        srv_b = self._make_server(self.id_b, "machine-b", "PC-B", port2)
        self.assertTrue(srv_b.start())

        prompted = []
        cli_a = self._make_client(
            self.id_a, "machine-a", "PC-A", self.trust_a,
            fingerprint_approval=lambda fp, peer: prompted.append(fp) or False,
            preapproved_fingerprint=outcome_a[0].accept["server_fingerprint"],
        )
        ok, err = _connect_client(cli_a, "127.0.0.1", port2)
        self.assertTrue(ok, err)
        self.assertEqual(prompted, [])
        self.assertTrue(_wait_until(lambda: cli_a.role_swap_available))

        # Client-initiated swap back (A requests B to swap back to A).
        req_seen = []
        srv_b.on_role_swap_requested = req_seen.append
        self.assertTrue(cli_a.request_role_swap())
        self.assertTrue(_wait_until(lambda: len(req_seen) == 1))
        cli_a.on_role_swap_prepare = lambda _p: {
            "accepted": True,
            "server_port": port1,
            "server_fingerprint": self.id_a.fingerprint,
            "server_mac_address": None,
        }
        committed_a = []
        cli_a.on_role_swap_commit = committed_a.append
        outcome_b = []
        done_b = threading.Event()
        inv_topo = DraftTopology("machine-b", (PlacedMachine(group_b, 0, 0), PlacedMachine(group_a, 1, 0))).validate().validated.activate(2)
        back_msg = swap_layout_plan_to_message(build_swap_layout_plan(inv_topo, new_server_id="machine-a", auto_apply=True))
        self.assertTrue(srv_b.initiate_role_swap(
            session_id=req_seen[0],
            layout_payload=back_msg,
            on_complete=lambda o: (outcome_b.append(o), done_b.set()),
        ))
        self.assertTrue(done_b.wait(5.0))
        self.assertTrue(outcome_b[0].committed)
        self.assertTrue(_wait_until(lambda: len(committed_a) == 1))
        self.assertEqual(committed_a[0]["layout_plan"].new_client_placement, (-1, 0))

    def test_mismatched_existing_pin_aborts_before_teardown(self):
        port = _free_port_block()
        port2 = _free_port_block()
        # Pre-pin a DIFFERENT fingerprint for 127.0.0.1:port2 on A.
        wrong_fp = "f" * 64
        self.trust_a.commit(self.trust_a.peer_id("127.0.0.1", port2), wrong_fp)

        srv_a = self._make_server(self.id_a, "machine-a", "PC-A", port)
        self.assertTrue(srv_a.start())
        cli_b = self._make_client(
            self.id_b, "machine-b", "PC-B", self.trust_b,
            fingerprint_approval=lambda fp, peer: True,
        )
        ok, err = _connect_client(cli_b, "127.0.0.1", port)
        self.assertTrue(ok, err)
        self.assertTrue(_wait_until(lambda: cli_b.role_swap_available))

        aborted = []
        cli_b.on_role_swap_aborted = aborted.append
        cli_b.on_role_swap_prepare = lambda _p: {
            "accepted": True,
            "server_port": port2,
            "server_fingerprint": self.id_b.fingerprint,
            "server_mac_address": None,
        }
        outcomes = []
        done = threading.Event()
        sole = srv_a.one_to_one_session()
        srv_a.initiate_role_swap(
            session_id=sole.session_id,
            validate_accept=lambda acc: verify_swap_peer_trust(
                self.trust_a,
                host=sole.peer_address,
                port=acc["server_port"],
                expected_fingerprint=acc["server_fingerprint"],
            ),
            on_complete=lambda o: (outcomes.append(o), done.set()),
        )
        self.assertTrue(done.wait(5.0))
        self.assertFalse(outcomes[0].committed)
        self.assertEqual(outcomes[0].reason, "identity_changed")
        self.assertTrue(_wait_until(lambda: aborted == ["identity_changed"]))
        # Existing pin is untouched and server routing resumed.
        self.assertEqual(self.trust_a.load(self.trust_a.peer_id("127.0.0.1", port2)), wrong_fp)
        self.assertFalse(srv_a.routing_suspended)

    def test_preapproved_fingerprint_mismatch_raises_peer_identity_changed(self):
        port = _free_port_block()
        srv = self._make_server(self.id_b, "machine-b", "PC-B", port)
        self.assertTrue(srv.start())
        nc = NetworkClient(
            "secret",
            role="control",
            trust_store=self.trust_a,
            preapproved_fingerprint="d" * 64,
        )
        done = threading.Event()
        result = {}
        nc.connect("127.0.0.1", port, lambda ok, err: (result.update(ok=ok, err=err), done.set()))
        self.assertTrue(done.wait(5.0))
        self.assertFalse(result["ok"])
        self.assertIsInstance(nc.last_error, PeerIdentityChanged)

    def test_peer_reject_timeout_and_disconnect_resume_routing(self):
        port = _free_port_block()
        srv = self._make_server(self.id_a, "machine-a", "PC-A", port)
        self.assertTrue(srv.start())
        cli = self._make_client(
            self.id_b, "machine-b", "PC-B", self.trust_b,
            fingerprint_approval=lambda fp, peer: True,
        )
        ok, err = _connect_client(cli, "127.0.0.1", port)
        self.assertTrue(ok, err)
        self.assertTrue(_wait_until(lambda: cli.role_swap_available))

        # 1. Peer rejects prepare.
        cli.on_role_swap_prepare = lambda _p: {"accepted": False, "reason": "busy"}
        out = []
        done = threading.Event()
        srv.initiate_role_swap(
            session_id=srv.one_to_one_session().session_id,
            on_complete=lambda o: (out.append(o), done.set()),
        )
        self.assertTrue(done.wait(5.0))
        self.assertFalse(out[0].committed)
        self.assertEqual(out[0].reason, "busy")
        self.assertFalse(srv.routing_suspended)

        # 2. Peer hangs past prepare_timeout.
        def slow(_p):
            time.sleep(0.5)
            return {"accepted": False, "reason": "cancelled"}

        cli.on_role_swap_prepare = slow
        out2 = []
        done2 = threading.Event()
        aborted = []
        cli.on_role_swap_aborted = aborted.append
        srv.initiate_role_swap(
            session_id=srv.one_to_one_session().session_id,
            prepare_timeout=0.15,
            on_complete=lambda o: (out2.append(o), done2.set()),
        )
        self.assertTrue(done2.wait(5.0))
        self.assertFalse(out2[0].committed)
        self.assertEqual(out2[0].reason, "timeout")
        self.assertFalse(srv.routing_suspended)
        self.assertTrue(_wait_until(lambda: "timeout" in aborted))

        # 3. Peer disconnects mid-prepare.
        def drop(_p):
            cli.disconnect()
            return {"accepted": False, "reason": "disconnected"}

        cli.on_role_swap_prepare = drop
        out3 = []
        done3 = threading.Event()
        srv.initiate_role_swap(
            session_id=srv.one_to_one_session().session_id,
            prepare_timeout=2.0,
            on_complete=lambda o: (out3.append(o), done3.set()),
        )
        self.assertTrue(done3.wait(5.0))
        self.assertFalse(out3[0].committed)
        self.assertEqual(out3[0].reason, "disconnected")
        self.assertTrue(srv.routing_suspended)
        self.assertTrue(_wait_until(lambda: srv.one_to_one_session() is None))


if __name__ == "__main__":
    unittest.main()
