import random
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.client import ConduitClient
from app.configured_networks import (
    ConfiguredNetworkStore,
    build_announce_packet,
    deserialize_topology_for_network,
    generate_signing_keypair,
    serialize_topology_for_network,
    sign_topology_sync,
    verify_challenge_packet,
)
from app.crypto import IdentityStore
from app.display_topology import Display, DraftTopology, MachineDisplayGroup, NativeRect, PlacedMachine
from app.network import PeerIdentityChanged, ServerUnavailable
from app.server import ConduitServer
from app.trust import PeerTrustStore


class _MemoryProtector:
    def protect(self, data):
        return b"ENC:" + bytes(b ^ 0x3C for b in data)

    def unprotect(self, data):
        return bytes(b ^ 0x3C for b in data[4:])


def _free_port_block():
    for _ in range(50):
        base = random.randrange(30000, 48000, 4)
        socks = []
        try:
            for offset in range(3):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.bind(("0.0.0.0", base + offset))
                socks.append(s)
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.bind(("0.0.0.0", base + 3))
            udp.close()
            return base
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("No free 4-port block found")


class ConfiguredNetworkProtocolTests(unittest.TestCase):
    def _make_endpoint_pair(self, tmp_dir, port):
        root = Path(tmp_dir)
        srv_identity = IdentityStore(root / "srv_id", legacy_root=False, protector=_MemoryProtector()).load_or_create()
        cli_identity = IdentityStore(root / "cli_id", legacy_root=False, protector=_MemoryProtector()).load_or_create()
        srv_cn_store = ConfiguredNetworkStore(root / "srv_cn", protector=_MemoryProtector())
        cli_cn_store = ConfiguredNetworkStore(root / "cli_cn", protector=_MemoryProtector())
        srv_trust = PeerTrustStore(root / "srv_trust", protector=_MemoryProtector())
        cli_trust = PeerTrustStore(root / "cli_trust", protector=_MemoryProtector())

        srv_load = patch("app.server.load_identity", return_value=srv_identity)
        cli_load = patch("app.client.load_identity", return_value=cli_identity)
        srv_mid = patch("app.server.windows_machine_id", return_value="windows:server-1")
        cli_mid = patch("app.client.windows_machine_id", return_value="windows:client-1")
        for p in (srv_load, cli_load, srv_mid, cli_mid):
            p.start()
            self.addCleanup(p.stop)

        srv_bh = patch("app.server.BrowserHandoffDesktop")
        cli_bh = patch("app.client.BrowserHandoffDesktop")
        srv_mo = patch("app.server.WinEventMoveObserver")
        cli_mo = patch("app.client.WinEventMoveObserver")
        srv_hk = patch("app.server.GlobalHotkeyMonitor")
        cli_hk = patch("app.client.GlobalHotkeyMonitor")
        srv_phk = patch("app.server.WindowsPasteHotkeyMonitor")
        cli_phk = patch("app.client.WindowsPasteHotkeyMonitor")
        srv_cb = patch("app.server.ClipboardHandler")
        cli_cb = patch("app.client.ClipboardHandler")
        cli_dm = patch("app.client.DisplayChangeMonitor")
        cli_dd = patch("app.client.WindowsDisplayDiscovery")
        for p in (srv_bh, cli_bh, srv_mo, cli_mo, srv_hk, cli_hk, srv_phk, cli_phk, srv_cb, cli_cb, cli_dm, cli_dd):
            p.start()
            self.addCleanup(p.stop)

        server = ConduitServer(
            password="initial-password",
            port=port,
            configured_network_store=srv_cn_store,
        )
        server.server_windows_name = "TestServer"
        client = ConduitClient(
            password="initial-password",
            fingerprint_approval=lambda _fp, _peer: True,
            trust_store=cli_trust,
            configured_network_store=cli_cn_store,
        )
        client.windows_name = "TestClient"
        return server, client, srv_cn_store, cli_cn_store, srv_identity, cli_identity, cli_trust

    def test_enroll_reconnect_passwordless_and_reject_bad_key_or_password(self):
        port = _free_port_block()
        with tempfile.TemporaryDirectory() as tmp:
            server, client, srv_cn_store, cli_cn_store, srv_id, _cli_id, cli_trust = self._make_endpoint_pair(tmp, port)
            self.assertTrue(server.start())
            try:
                connected = threading.Event()
                conn_res = []
                client.connect("127.0.0.1", port, lambda ok, err: (conn_res.append((ok, err)), connected.set()))
                self.assertTrue(connected.wait(timeout=8.0))
                self.assertEqual(conn_res, [(True, None)])

                # Wait until Server marks session ready.
                deadline = time.monotonic() + 5.0
                while not server.session_registry.ready_sessions() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(server.session_registry.ready_sessions()), 1)

                # Enroll from Server.
                enrolled_srv = threading.Event()
                enrolled_cli = threading.Event()
                srv_out = []
                cli_out = []
                client.on_configured_network_enrolled = lambda net: (cli_out.append(net), enrolled_cli.set())
                self.assertTrue(
                    server.enroll_configured_network(
                        network_name="Home Group",
                        on_complete=lambda ok, net, err: (srv_out.append((ok, net, err)), enrolled_srv.set()),
                    )
                )
                self.assertTrue(enrolled_srv.wait(timeout=5.0))
                self.assertTrue(srv_out[0][0], srv_out[0][2])
                self.assertTrue(enrolled_cli.wait(timeout=5.0))
                network = srv_out[0][1]
                self.assertEqual(network.network_id, cli_out[0].network_id)
                self.assertEqual(network.name, "Home Group")

                # Verify LanDiscoveryResponder answers configured-network announce with ready=True.
                replies = []
                announce, nonce = build_announce_packet(network, "windows:client-1")
                with patch("app.network_watcher.is_lan_ipv4", return_value=True):
                    server._handle_cn_discovery_packet(
                        announce, ("192.168.1.50", 40000), lambda p, a: replies.append((p, a))
                    )
                self.assertEqual(len(replies), 1)
                verified = verify_challenge_packet(replies[0][0], network, nonce, "windows:client-1")
                self.assertIsNotNone(verified)
                self.assertTrue(verified[2])

                # Client-initiated enrollment request triggers server callback.
                req_seen = threading.Event()
                server.on_configured_network_request = lambda sid, name: req_seen.set()
                self.assertTrue(client.request_configured_network("Renamed Group"))
                self.assertTrue(req_seen.wait(timeout=3.0))

                client.disconnect()
            finally:
                server.stop()

            # Restart Server in configured-network-only mode (password auth DISABLED).
            port2 = _free_port_block()
            updated_net = network.__class__.from_dict(dict(network.to_dict(), port=port2))
            srv_cn_store.upsert_network(updated_net)
            cli_cn_store.upsert_network(updated_net)

            cn_server = ConduitServer(
                password=None,
                port=port2,
                allow_password_auth=False,
                configured_network_store=srv_cn_store,
                configured_network_id=updated_net.network_id,
            )
            cn_server.server_windows_name = "TestServer"
            self.assertTrue(cn_server.start())
            try:
                # 1. Password attempt must be rejected because password auth is disabled.
                pw_client = ConduitClient(
                    password="initial-password",
                    fingerprint_approval=lambda _fp, _peer: True,
                    trust_store=cli_trust,
                )
                done = threading.Event()
                res = []
                pw_client.connect("127.0.0.1", port2, lambda ok, err: (res.append((ok, err)), done.set()))
                self.assertTrue(done.wait(timeout=6.0))
                self.assertFalse(res[0][0])
                pw_client.disconnect()

                # 2. Wrong Ed25519 key must be rejected!
                bad_key_client = ConduitClient(
                    password="",
                    trust_store=cli_trust,
                    configured_network=updated_net,
                    signing_key_loader=generate_signing_keypair,
                )
                done2 = threading.Event()
                res2 = []
                bad_key_client.connect("127.0.0.1", port2, lambda ok, err: (res2.append((ok, err)), done2.set()))
                self.assertTrue(done2.wait(timeout=6.0))
                self.assertFalse(res2[0][0])
                self.assertIsInstance(bad_key_client.control_network.last_error, PeerIdentityChanged)
                bad_key_client.disconnect()

                # 3. Genuine enrolled Client connects passwordless across all 3 lanes!
                good_client = ConduitClient(
                    password="",
                    trust_store=cli_trust,
                    configured_network=updated_net,
                    configured_network_store=cli_cn_store,
                    fingerprint_approval=lambda _fp, _peer: (_ for _ in ()).throw(
                        AssertionError("Pairing dialog must never appear for configured network")
                    ),
                )
                done3 = threading.Event()
                res3 = []
                good_client.connect("127.0.0.1", port2, lambda ok, err: (res3.append((ok, err)), done3.set()))
                self.assertTrue(done3.wait(timeout=8.0))
                self.assertEqual(res3, [(True, None)])
                self.assertEqual(good_client.control_network.session_info.get("auth_method"), "configured_network")
                self.assertEqual(
                    good_client.control_network.session_info.get("network_id"),
                    updated_net.network_id,
                )
                # Confirm passwordless role swap prepare accepts ephemeral swap_secret!
                resp = good_client._default_role_swap_prepare_response({"swap_secret": "ephemeral-secret"})
                self.assertTrue(resp["accepted"])

                # Signed topology sync updates Client store; tampered sig / mismatched cert rejected.
                srv_group = MachineDisplayGroup(
                    "windows:server-1", "TestServer",
                    (Display("s1", NativeRect(0, 0, 1920, 1080), 100, 0, True),),
                )
                cli_group = MachineDisplayGroup(
                    "windows:client-1", "TestClient",
                    (Display("c1", NativeRect(0, 0, 1920, 1080), 100, 0, True),),
                )
                topo = DraftTopology(
                    server_id="windows:server-1",
                    machines=(PlacedMachine(srv_group, 0, 0), PlacedMachine(cli_group, 1, 0)),
                ).validate().validated.activate(version=2)
                self.assertTrue(
                    cn_server.sync_configured_network_topology(
                        updated_net.network_id,
                        topo,
                        store=srv_cn_store,
                    )
                )
                sync_deadline = time.monotonic() + 3.0
                while cli_cn_store.find_network(updated_net.network_id).topology is None and time.monotonic() < sync_deadline:
                    time.sleep(0.05)
                synced_cli = cli_cn_store.find_network(updated_net.network_id)
                self.assertIsNotNone(synced_cli.topology)
                self.assertEqual(
                    deserialize_topology_for_network(synced_cli.topology).server_id,
                    "windows:server-1",
                )

                # Tampered signature must be rejected.
                self.assertFalse(
                    good_client.on_configured_network_topology_sync({
                        "network_id": updated_net.network_id,
                        "topology": None,
                        "updated_at": round(time.time(), 3),
                        "server_sig": "AAAA",
                    })
                )
                self.assertIsNotNone(cli_cn_store.find_network(updated_net.network_id).topology)

                # Mismatched TLS cert fingerprint must be rejected even with valid signature.
                srv_priv, _srv_pub = srv_cn_store.load_or_create_signing_key()
                ts = round(time.time(), 3)
                valid_sig = sign_topology_sync(
                    srv_priv,
                    network_id=updated_net.network_id,
                    topology_dict=None,
                    updated_at=ts,
                )
                with patch.object(good_client.control_network, "peer_certificate_fingerprint", return_value="ff" * 32):
                    self.assertFalse(
                        good_client.on_configured_network_topology_sync({
                            "network_id": updated_net.network_id,
                            "topology": None,
                            "updated_at": ts,
                            "server_sig": valid_sig,
                        })
                    )
                self.assertIsNotNone(cli_cn_store.find_network(updated_net.network_id).topology)

                # preserve_network_key=True re-enrollment keeps existing network_key and marks silent.
                re_done = threading.Event()
                re_out = []
                cli_re_done = threading.Event()
                good_client.on_configured_network_enrolled = lambda _net: cli_re_done.set()
                self.assertTrue(
                    cn_server.enroll_configured_network(
                        topology_dict=topo,
                        store=srv_cn_store,
                        existing_network_id=updated_net.network_id,
                        preserve_network_key=True,
                        silent=True,
                        on_complete=lambda ok, net, err: (re_out.append((ok, net, err)), re_done.set()),
                    )
                )
                self.assertTrue(re_done.wait(timeout=5.0))
                self.assertTrue(re_out[0][0], re_out[0][2])
                self.assertEqual(re_out[0][1].network_key, updated_net.network_key)
                self.assertTrue(cli_re_done.wait(timeout=5.0))
                self.assertTrue(good_client._last_cn_enroll_silent)

                good_client.disconnect()
            finally:
                cn_server.stop()


if __name__ == "__main__":
    unittest.main()
