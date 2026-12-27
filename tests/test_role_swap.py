import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.display_topology import (
    Display,
    DraftTopology,
    MachineDisplayGroup,
    NativeRect,
    PlacedMachine,
)
from app.role_swap import (
    build_swap_layout_plan,
    invert_one_to_one_topology,
    is_one_to_one_server,
    normalize_fingerprint,
    swap_layout_plan_from_message,
    swap_layout_plan_to_message,
    validate_role_swap_accept,
    validate_role_swap_prepare,
    verify_swap_peer_trust,
)
from app.session import SessionRegistry
from app.trust import PeerTrustStore


class _MemoryProtector:
    def protect(self, data):
        return bytes(reversed(data))

    def unprotect(self, data):
        return bytes(reversed(data))


class _FakeLane:
    def disconnect(self):
        pass


def _group(machine_id, name, monitors):
    displays = tuple(
        Display(
            display_id=disp_id,
            rect=NativeRect(*rect),
            work_rect=NativeRect(*rect),
            dpi_percent=100,
            orientation=0,
            primary=primary,
            enabled=True,
        )
        for disp_id, rect, primary in monitors
    )
    return MachineDisplayGroup(machine_id=machine_id, windows_name=name, displays=displays)


class RoleSwapCoreTests(unittest.TestCase):
    def test_invert_single_monitor_all_four_directions(self):
        a = _group("machine-a", "PC-A", [("a1", (0, 0, 1920, 1080), True)])
        b = _group("machine-b", "PC-B", [("b1", (0, 0, 2560, 1440), True)])
        for bx, by in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            with self.subTest(placement=(bx, by)):
                draft = DraftTopology("machine-a", (PlacedMachine(a, 0, 0), PlacedMachine(b, bx, by)))
                active = draft.validate().validated.activate(1)
                inverted, placement = invert_one_to_one_topology(active, "machine-b")
                self.assertEqual(inverted.server_id, "machine-b")
                self.assertEqual(placement, (-bx, -by))
                by_id = {m.group.machine_id: m for m in inverted.machines}
                self.assertEqual((by_id["machine-b"].x, by_id["machine-b"].y), (0, 0))
                self.assertEqual((by_id["machine-a"].x, by_id["machine-a"].y), (-bx, -by))
                self.assertEqual(set(inverted.edge_mappings), set(active.edge_mappings))

                # Double inversion restores original coordinates and edges exactly.
                restored, back_placement = invert_one_to_one_topology(inverted, "machine-a")
                self.assertEqual(restored.server_id, "machine-a")
                self.assertEqual(back_placement, (bx, by))
                self.assertEqual(set(restored.edge_mappings), set(active.edge_mappings))

    def test_invert_multi_monitor_preserves_exact_cell_geometry_and_edges(self):
        # Machine A has primary (0,0) and secondary (-1,0).
        # Machine B has primary (0,0) and secondary (0,-1), placed at (1, 1) so B2 touches A1 on right!
        a = _group(
            "machine-a",
            "PC-A",
            [
                ("a1", (0, 0, 1920, 1080), True),
                ("a2", (-1920, 0, 0, 1080), False),
            ],
        )
        b = _group(
            "machine-b",
            "PC-B",
            [
                ("b1", (0, 0, 1920, 1080), True),
                ("b2", (0, -1080, 1920, 0), False),
            ],
        )
        active = DraftTopology(
            "machine-a",
            (PlacedMachine(a, 0, 0), PlacedMachine(b, 1, 1)),
        ).validate().validated.activate(3)
        inverted, placement = invert_one_to_one_topology(active, "machine-b")
        self.assertEqual(placement, (-1, -1))
        self.assertEqual(set(inverted.edge_mappings), set(active.edge_mappings))

    def test_invert_rejects_one_or_three_machines(self):
        a = _group("a", "A", [("a1", (0, 0, 1920, 1080), True)])
        b = _group("b", "B", [("b1", (0, 0, 1920, 1080), True)])
        c = _group("c", "C", [("c1", (0, 0, 1920, 1080), True)])
        solo = DraftTopology("a", (PlacedMachine(a, 0, 0),)).validate().validated
        triple = DraftTopology(
            "a",
            (PlacedMachine(a, 0, 0), PlacedMachine(b, 1, 0), PlacedMachine(c, -1, 0)),
        ).validate().validated
        with self.assertRaises(ValueError):
            invert_one_to_one_topology(solo, "b")
        with self.assertRaises(ValueError):
            invert_one_to_one_topology(triple, "b")
        with self.assertRaises(ValueError):
            invert_one_to_one_topology(
                DraftTopology("a", (PlacedMachine(a, 0, 0), PlacedMachine(b, 1, 0))),
                "a",
            )

    def test_swap_layout_plan_round_trip_and_strict_validation(self):
        a = _group("machine-a", "PC-A", [("a1", (0, 0, 1920, 1080), True)])
        b = _group("machine-b", "PC-B", [("b1", (0, 0, 1280, 720), True)])
        active = DraftTopology("machine-a", (PlacedMachine(a, 0, 0), PlacedMachine(b, -1, 0))).validate().validated.activate(2)
        plan = build_swap_layout_plan(active, new_server_id="machine-b", auto_apply=True)
        payload = swap_layout_plan_to_message(plan)
        parsed = swap_layout_plan_from_message(payload)
        self.assertEqual(parsed, plan)

        for bad in (
            None,
            {**payload, "new_client_placement": [True, 0]},
            {**payload, "auto_apply": 1},
            {**payload, "new_client_id": payload["new_server_id"]},
            {**payload, "expected_server_group": {**payload["expected_server_group"], "machine_id": "other"}},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    swap_layout_plan_from_message(bad)

    def test_verify_swap_peer_trust_checks_existing_mac_and_ip_pins(self):
        fp1 = "a" * 64
        fp2 = "b" * 64
        mac = "AA:BB:CC:DD:EE:01"
        with tempfile.TemporaryDirectory() as tmp:
            store = PeerTrustStore(Path(tmp), protector=_MemoryProtector())
            # Unpinned is allowed.
            self.assertTrue(
                verify_swap_peer_trust(store, host="192.168.1.50", port=28903, expected_fingerprint=fp1, mac=mac)
            )
            # Matching MAC pin is allowed.
            store.commit(store.mac_peer_id(mac, 28903), fp1)
            self.assertTrue(
                verify_swap_peer_trust(store, host="192.168.1.50", port=28903, expected_fingerprint=fp1, mac=mac)
            )
            # Mismatched MAC pin is rejected.
            self.assertFalse(
                verify_swap_peer_trust(store, host="192.168.1.50", port=28903, expected_fingerprint=fp2, mac=mac)
            )
            # Mismatched IP pin is rejected even if MAC is unpinned.
            store.commit(store.peer_id("192.168.1.60", 28903), fp1)
            self.assertFalse(
                verify_swap_peer_trust(store, host="192.168.1.60", port=28903, expected_fingerprint=fp2, mac="AA:BB:CC:DD:EE:02")
            )

    def test_is_one_to_one_server_states(self):
        registry = SessionRegistry("pw")
        server = SimpleNamespace(_running=True, session_registry=registry)
        self.assertIsNone(is_one_to_one_server(None))
        self.assertIsNone(is_one_to_one_server(SimpleNamespace(_running=False, session_registry=registry)))
        self.assertIsNone(is_one_to_one_server(server))

        # 1 partial session -> None
        a1 = registry.authenticate_control("pw", peer_identity="m1", windows_name="M1", peer_address="127.0.0.1", lane=_FakeLane())
        self.assertIsNone(is_one_to_one_server(server))

        # 1 ready session -> returns session
        registry.bind_lane(a1.data_token, "data", a1.session_id, peer_identity="m1", peer_address="127.0.0.1", lane=_FakeLane())
        registry.bind_lane(a1.file_token, "file", a1.session_id, peer_identity="m1", peer_address="127.0.0.1", lane=_FakeLane())
        sole = is_one_to_one_server(server)
        self.assertIsNotNone(sole)
        self.assertEqual(sole.session_id, a1.session_id)

        # 1 ready + 1 partial -> None
        a2 = registry.authenticate_control("pw", peer_identity="m2", windows_name="M2", peer_address="127.0.0.1", lane=_FakeLane())
        self.assertIsNone(is_one_to_one_server(server))

        # 2 ready -> None
        registry.bind_lane(a2.data_token, "data", a2.session_id, peer_identity="m2", peer_address="127.0.0.1", lane=_FakeLane())
        registry.bind_lane(a2.file_token, "file", a2.session_id, peer_identity="m2", peer_address="127.0.0.1", lane=_FakeLane())
        self.assertIsNone(is_one_to_one_server(server))

        # Close 2nd -> back to 1 ready
        registry.close(a2.session_id)
        self.assertIsNotNone(is_one_to_one_server(server))

        # Pending candidate (with capacity=1) -> None
        reg1 = SessionRegistry("pw", capacity=1)
        s1 = reg1.authenticate_control("pw", peer_identity="x1", windows_name="X1", peer_address="127.0.0.1", lane=_FakeLane())
        reg1.bind_lane(s1.data_token, "data", s1.session_id, peer_identity="x1", peer_address="127.0.0.1", lane=_FakeLane())
        reg1.bind_lane(s1.file_token, "file", s1.session_id, peer_identity="x1", peer_address="127.0.0.1", lane=_FakeLane())
        srv1 = SimpleNamespace(_running=True, session_registry=reg1)
        self.assertIsNotNone(is_one_to_one_server(srv1))
        reg1.authenticate_control("pw", peer_identity="x2", windows_name="X2", peer_address="127.0.0.1", lane=_FakeLane())
        self.assertIsNone(is_one_to_one_server(srv1))

    def test_validate_prepare_and_accept_messages(self):
        fp = "C" * 64
        self.assertEqual(normalize_fingerprint(fp), "c" * 64)
        self.assertIsNone(normalize_fingerprint("xyz"))
        prep = validate_role_swap_prepare({
            "swap_id": "swap-1",
            "server_machine_id": "id-a",
            "server_windows_name": "PC-A",
            "server_port": 28903,
            "server_mac_address": "aa-bb-cc-dd-ee-ff",
        })
        self.assertEqual(prep["server_mac_address"], "AA:BB:CC:DD:EE:FF")
        acc = validate_role_swap_accept({
            "swap_id": "swap-1",
            "server_port": 28910,
            "server_fingerprint": fp,
            "server_machine_id": "id-b",
            "server_windows_name": "PC-B",
        }, expected_swap_id="swap-1")
        self.assertEqual(acc["server_fingerprint"], "c" * 64)
        with self.assertRaises(ValueError):
            validate_role_swap_accept({
                "swap_id": "wrong",
                "server_port": 28910,
                "server_fingerprint": fp,
                "server_machine_id": "id-b",
                "server_windows_name": "PC-B",
            }, expected_swap_id="swap-1")


if __name__ == "__main__":
    unittest.main()
