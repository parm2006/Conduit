import json
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.configured_networks import (
    ConfiguredMember,
    ConfiguredNetwork,
    build_announce_packet,
    generate_network_id,
    generate_network_key,
    generate_signing_keypair,
    verify_announce_packet,
)
from app.crypto import IdentityStore
from app.file_transfer.transport import FileLaneClient, FileLaneServer
from app.machine_network import LanDiscoveryResponder, discover_server_ip
from app.network import NetworkClient, NetworkServer
from app.session import SessionRegistry
from app.trust import PeerTrustStore
from app.wire_stealth import (
    CONDUIT_DISCOVERY_UDP_KEY,
    FREE_AUTH_ATTEMPTS,
    HARD_BLOCK_AUTH_FAILURES,
    KNOCK_SIZE,
    PeerAuthGuard,
    build_tcp_knock,
    open_udp_packet,
    seal_udp_packet,
    verify_tcp_knock,
)


class _MemoryProtector:
    def protect(self, data):
        return b"ENC:" + bytes(b ^ 0x55 for b in data)

    def unprotect(self, data):
        return bytes(b ^ 0x55 for b in data[4:])


def _free_udp_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class WireStealthPrimitiveTests(unittest.TestCase):
    def test_tcp_knock_is_fixed_size_role_bound_and_rejects_replay(self):
        seen = {}
        knock = build_tcp_knock("control")
        self.assertEqual(len(knock), KNOCK_SIZE)
        self.assertFalse(verify_tcp_knock(knock, "data", seen_nonces=seen, now=10.0))
        self.assertFalse(verify_tcp_knock(knock[:-1], "control", seen_nonces=seen, now=10.0))
        tampered = bytearray(knock)
        tampered[-1] ^= 0x01
        self.assertFalse(verify_tcp_knock(bytes(tampered), "control", seen_nonces=seen, now=10.0))
        self.assertTrue(verify_tcp_knock(knock, "control", seen_nonces=seen, now=10.0))
        self.assertFalse(verify_tcp_knock(knock, "control", seen_nonces=seen, now=11.0))

    def test_udp_envelope_is_opaque_and_binds_key_and_aad(self):
        key = b"\x11" * 32
        wrong_key = b"\x22" * 32
        plaintext = b'{"type":"conduit_discover","nonce":"0123456789abcdef"}'
        sealed = seal_udp_packet(key, plaintext, aad=b"test-aad")
        self.assertNotIn(b"conduit", sealed.lower())
        self.assertIsNone(open_udp_packet(wrong_key, sealed, aad=b"test-aad"))
        self.assertIsNone(open_udp_packet(key, sealed, aad=b"other-aad"))
        tampered = bytearray(sealed)
        tampered[-1] ^= 0xFF
        self.assertIsNone(open_udp_packet(key, bytes(tampered), aad=b"test-aad"))
        self.assertEqual(open_udp_packet(key, sealed, aad=b"test-aad"), plaintext)

    def test_peer_auth_guard_10_free_then_exponential_backoff_then_ip_block(self):
        now = [100.0]
        blocked_events = []
        guard = PeerAuthGuard(
            clock=lambda: now[0],
            on_ip_blocked=lambda ip, reason: blocked_events.append((ip, reason)),
        )
        ip = "192.0.2.50"

        for _ in range(FREE_AUTH_ATTEMPTS):
            action, wait = guard.record_auth_failure(ip)
            self.assertEqual((action, wait), ("allowed", 0.0))
            self.assertTrue(guard.check_allowed(ip)[0])

        expected_delays = (2.0, 4.0, 8.0, 16.0, 32.0)
        for idx, delay in enumerate(expected_delays, start=FREE_AUTH_ATTEMPTS + 1):
            self.assertLess(idx, HARD_BLOCK_AUTH_FAILURES)
            action, wait = guard.record_auth_failure(ip)
            self.assertEqual((action, wait), ("backoff", delay))
            allowed, reason, _rem = guard.check_allowed(ip)
            self.assertFalse(allowed)
            self.assertEqual(reason, "backoff")
            now[0] += delay + 0.1
            self.assertTrue(guard.check_allowed(ip)[0])

        action, wait = guard.record_auth_failure(ip)
        self.assertEqual((action, wait), ("blocked", 900.0))
        self.assertTrue(guard.is_blocked(ip))
        self.assertEqual(blocked_events, [(ip, "auth_failures")])
        allowed, reason, _rem = guard.check_allowed(ip)
        self.assertFalse(allowed)
        self.assertEqual(reason, "blocked")

        # Duplicate failure while blocked does not re-emit notification.
        guard.record_auth_failure(ip)
        self.assertEqual(len(blocked_events), 1)

        # Success clears non-blocked failure history.
        ip2 = "192.0.2.51"
        for _ in range(5):
            guard.record_auth_failure(ip2)
        guard.record_success(ip2)
        for _ in range(FREE_AUTH_ATTEMPTS):
            action, _wait = guard.record_auth_failure(ip2)
            self.assertEqual(action, "allowed")

        # Block expires after 15 minutes.
        now[0] += 901.0
        self.assertTrue(guard.check_allowed(ip)[0])
        self.assertFalse(guard.is_blocked(ip))

    def test_configured_network_udp_packets_hide_type_and_reject_wrong_key(self):
        _, srv_pub = generate_signing_keypair()
        _, cli_pub = generate_signing_keypair()
        net = ConfiguredNetwork(
            network_id=generate_network_id(),
            name="Stealth Lab",
            network_key=generate_network_key(),
            port=28903,
            members=(
                ConfiguredMember("windows:srv", "Host", "server", srv_pub, "aa" * 32),
                ConfiguredMember("windows:cli", "Laptop", "client", cli_pub, "bb" * 32),
            ),
        )
        other_net = ConfiguredNetwork(
            network_id=generate_network_id(),
            name="Other Lab",
            network_key=generate_network_key(),
            port=28903,
            members=net.members,
        )
        packet, _nonce = build_announce_packet(net, "windows:cli")
        self.assertNotIn(b"conduit", packet.lower())
        self.assertNotIn(b"28903", packet)
        self.assertIsNone(verify_announce_packet(packet, [other_net], "windows:srv"))
        self.assertIsNotNone(verify_announce_packet(packet, [other_net, net], "windows:srv"))


class WireStealthLiveIntegrationTests(unittest.TestCase):
    def test_raw_tls_scanner_gets_zero_bytes_and_no_certificate(self):
        with tempfile.TemporaryDirectory() as tmp:
            identity = IdentityStore(Path(tmp) / "id", legacy_root=False, protector=_MemoryProtector()).load_or_create()
            server = NetworkServer(
                "secret-pass",
                "127.0.0.1",
                0,
                role="control",
                coordinator=SessionRegistry("secret-pass"),
                identity=identity,
            )
            file_server = FileLaneServer(identity=identity, host="127.0.0.1", port=0)
            self.assertTrue(server.start())
            self.assertTrue(file_server.start())
            try:
                for port in (server.port, file_server.port):
                    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                    raw = socket.create_connection(("127.0.0.1", port), timeout=1.5)
                    try:
                        raw.settimeout(1.5)
                        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
                            context.wrap_socket(raw, server_hostname="127.0.0.1")
                    finally:
                        raw.close()
                    raw2 = socket.create_connection(("127.0.0.1", port), timeout=1.5)
                    try:
                        raw2.settimeout(1.0)
                        raw2.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n" + b"\x00" * KNOCK_SIZE)
                        try:
                            data = raw2.recv(64)
                        except (ConnectionResetError, ConnectionAbortedError):
                            data = b""
                        self.assertEqual(data, b"")
                    finally:
                        raw2.close()
            finally:
                file_server.stop()
                server.stop()

    def test_network_server_blocks_ip_after_repeated_bad_passwords(self):
        blocked = []
        clock_now = [0.0]
        guard = PeerAuthGuard(
            clock=lambda: clock_now[0],
            on_ip_blocked=lambda ip, reason: blocked.append((ip, reason)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            identity = IdentityStore(Path(tmp) / "id", legacy_root=False, protector=_MemoryProtector()).load_or_create()
            trust = PeerTrustStore(Path(tmp) / "trust", protector=_MemoryProtector())
            server = NetworkServer(
                "correct-password",
                "127.0.0.1",
                0,
                role="control",
                coordinator=SessionRegistry("correct-password"),
                identity=identity,
                auth_guard=guard,
            )
            self.assertTrue(server.start())
            try:
                for attempt in range(1, HARD_BLOCK_AUTH_FAILURES + 1):
                    if attempt > FREE_AUTH_ATTEMPTS:
                        clock_now[0] += 60.0
                    client = NetworkClient(
                        "wrong-password",
                        role="control",
                        trust_store=trust,
                        fingerprint_approval=lambda _fp, _peer: True,
                    )
                    done = threading.Event()
                    res = []
                    client.connect("127.0.0.1", server.port, lambda ok, err: (res.append((ok, err)), done.set()))
                    self.assertTrue(done.wait(timeout=5.0))
                    self.assertFalse(res[0][0])
                    client.disconnect()
                self.assertTrue(guard.is_blocked("127.0.0.1"))
                self.assertEqual(blocked, [("127.0.0.1", "auth_failures")])

                # Even the right password is now dropped silently while blocked.
                good = NetworkClient(
                    "correct-password",
                    role="control",
                    trust_store=trust,
                    fingerprint_approval=lambda _fp, _peer: True,
                )
                done2 = threading.Event()
                res2 = []
                good.connect("127.0.0.1", server.port, lambda ok, err: (res2.append((ok, err)), done2.set()))
                self.assertTrue(done2.wait(timeout=5.0))
                self.assertFalse(res2[0][0])
                good.disconnect()
            finally:
                server.stop()

    def test_encrypted_lan_discovery_ignores_plaintext_and_disables_when_cn_only(self):
        udp_port = _free_udp_port()
        responder = LanDiscoveryResponder(
            udp_port,
            server_port=28903,
            get_mac=lambda: "B8:9A:2A:12:AD:9F",
            get_machine_id=lambda: "windows:srv-1",
            allow_legacy_discovery=True,
            host="127.0.0.1",
        )
        self.assertTrue(responder.start())
        try:
            # Plaintext JSON probe must receive zero reply.
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe_sock.settimeout(0.2)
                raw = json.dumps({"type": "conduit_discover", "nonce": "0123456789abcdef"}).encode("utf-8")
                probe_sock.sendto(raw, ("127.0.0.1", udp_port))
                with self.assertRaises(socket.timeout):
                    probe_sock.recvfrom(512)
            finally:
                probe_sock.close()

            # Valid encrypted probe succeeds.
            self.assertEqual(
                discover_server_ip(
                    "B8:9A:2A:12:AD:9F",
                    28903,
                    discovery_port=udp_port,
                    timeout=0.35,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                ),
                "127.0.0.1",
            )
            # Confirm encrypted reply contains no plaintext identifier.
            self.assertNotIn(b"conduit", seal_udp_packet(CONDUIT_DISCOVERY_UDP_KEY, b"conduit_discover").lower())
        finally:
            responder.stop()

        # allow_legacy_discovery=False ignores even encrypted legacy probes.
        udp_port2 = _free_udp_port()
        cn_only = LanDiscoveryResponder(
            udp_port2,
            server_port=28903,
            get_mac=lambda: "B8:9A:2A:12:AD:9F",
            get_machine_id=lambda: "windows:srv-1",
            allow_legacy_discovery=False,
            host="127.0.0.1",
        )
        self.assertTrue(cn_only.start())
        try:
            self.assertIsNone(
                discover_server_ip(
                    "B8:9A:2A:12:AD:9F",
                    28903,
                    discovery_port=udp_port2,
                    timeout=0.2,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                )
            )
        finally:
            cn_only.stop()

    def test_file_lane_client_sends_valid_knock_and_connects(self):
        with tempfile.TemporaryDirectory() as tmp:
            identity = IdentityStore(Path(tmp) / "id", legacy_root=False, protector=_MemoryProtector()).load_or_create()
            server = FileLaneServer(identity=identity, host="127.0.0.1", port=0)
            token = server.issue_session()
            self.assertTrue(server.start())
            try:
                client = FileLaneClient()
                client.connect("127.0.0.1", server.port, identity.fingerprint, token, timeout=3.0)
                client.close()
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
