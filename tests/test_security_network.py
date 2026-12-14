import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.crypto import IdentityStore
from app.network import (
    ConnectionPhase, IncorrectPassword, NetworkClient, NetworkNode,
    NetworkServer, PairingTimeout, PeerIdentityChanged, ServerUnavailable,
    _ServerPeerConnection, _tls_client_context,
)
from app.session import CandidateDecision, SessionRegistry
from app.trust import PeerTrustStore


class FakeProtector:
    def protect(self, value):
        return b"p:" + bytes(value)[::-1]

    def unprotect(self, value):
        if not bytes(value).startswith(b"p:"):
            raise ValueError("invalid protected value")
        return bytes(value)[2:][::-1]


class FakeSocket:
    def __init__(self):
        self.closed = False

    def sendall(self, data):
        pass

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True


class NetworkGenerationTests(unittest.TestCase):
    def test_server_callback_identity_overwrites_claimed_wire_identity(self):
        captured = []

        class Owner:
            heartbeat_interval = 2
            heartbeat_timeout = 6

            def _trigger_callbacks(self, event_type, data):
                captured.append((event_type, data))

        connection = _ServerPeerConnection(
            Owner(),
            "real-session",
            "real-machine",
            ("192.0.2.1", 1234),
        )

        connection.trigger_callbacks("clipboard_sync", {
            "session_id": "spoofed-session",
            "peer_identity": "spoofed-machine",
        })

        self.assertEqual(captured[0][1]["session_id"], "real-session")
        self.assertEqual(captured[0][1]["peer_identity"], "real-machine")

    def test_pinned_tls_context_does_not_load_the_windows_ca_store(self):
        with patch(
            "app.network.ssl.create_default_context",
            side_effect=AssertionError("system trust store must not be loaded"),
        ):
            context = _tls_client_context()

        self.assertFalse(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)

    def test_stale_receive_loop_cannot_disconnect_replacement_socket(self):
        node = NetworkNode()
        first = FakeSocket()
        second = FakeSocket()
        first_generation = node._attach_socket(first)
        node._attach_socket(second)

        self.assertFalse(node._disconnect_socket(first, first_generation))

        self.assertTrue(node.connected)
        self.assertIs(node.sock, second)
        self.assertFalse(second.closed)

    def test_pairing_approval_has_a_deadline(self):
        blocker = threading.Event()
        client = NetworkClient(
            "secret",
            fingerprint_approval=lambda fingerprint, peer: blocker.wait(1),
            approval_timeout=0.01,
        )
        with self.assertRaises(PairingTimeout):
            client._request_pairing_approval("a" * 64, object())

    def test_pairing_ui_timeout_is_preserved_as_a_typed_failure(self):
        def timed_out(fingerprint, peer):
            raise PairingTimeout("pairing decision timed out")

        client = NetworkClient(
            "secret", fingerprint_approval=timed_out,
            approval_timeout=1,
        )
        with self.assertRaisesRegex(PairingTimeout, "decision timed out"):
            client._request_pairing_approval("a" * 64, object())


class SecureControlConnectionTests(unittest.TestCase):
    def setUp(self):
        self.identity_directory = tempfile.TemporaryDirectory()
        self.trust_directory = tempfile.TemporaryDirectory()
        self.identity = IdentityStore(
            self.identity_directory.name,
            legacy_root=False,
            protector=FakeProtector(),
        ).load_or_create()
        self.coordinator = SessionRegistry("secret")
        self._client_number = 0
        self.server = NetworkServer(
            "secret",
            "127.0.0.1",
            0,
            role="control",
            coordinator=self.coordinator,
            identity=self.identity,
            handshake_timeout=0.3,
            auth_timeout=0.5,
        )
        self.assertTrue(self.server.start())
        self.trust = PeerTrustStore(self.trust_directory.name, protector=FakeProtector())

    def tearDown(self):
        self.server.stop()
        self.identity_directory.cleanup()
        self.trust_directory.cleanup()

    def connect(self, password="secret", approval=lambda fingerprint, peer: True):
        event = threading.Event()
        result = []
        client = NetworkClient(
            password,
            trust_store=self.trust,
            fingerprint_approval=approval,
            handshake_timeout=1.0,
            auth_timeout=1.0,
        )
        self._client_number += 1
        client.peer_identity = f"test-device-{self._client_number}"
        client.windows_name = f"TestPC{self._client_number}"
        client.connect(
            "127.0.0.1",
            self.server.port,
            lambda success, error: (result.append((success, error)), event.set()),
        )
        self.assertTrue(event.wait(3), "connection callback did not run")
        return client, result[0]

    def test_logs_outgoing_client_and_incoming_server_signal(self):
        with self.assertLogs("app.network", level="INFO") as logs:
            client, result = self.connect()
        try:
            self.assertEqual(result, (True, None))
            output = "\n".join(logs.output)
            self.assertIn(
                "[client][control-lane] OUTGOING TCP connect to 127.0.0.1:",
                output,
            )
            self.assertIn(
                "[server][control-lane] INCOMING TCP candidate from "
                "127.0.0.1:",
                output,
            )
            self.assertIn(
                "[server][control-lane] INCOMING connection authenticated "
                "from 127.0.0.1:",
                output,
            )
        finally:
            client.disconnect()

    def test_pin_is_committed_only_after_full_lane_binding(self):
        client, result = self.connect()
        peer = self.trust.peer_id("127.0.0.1", self.server.port)
        try:
            self.assertEqual(result, (True, None))
            self.assertEqual(client.phase, ConnectionPhase.BINDING_LANES)
            self.assertIsNone(self.trust.load(peer))
            self.assertTrue(client.commit_peer_trust())
            self.assertEqual(client.phase, ConnectionPhase.CONNECTED)
            self.assertEqual(self.trust.load(peer), client.peer_certificate_fingerprint())
        finally:
            client.disconnect()

    def test_disconnect_before_lane_binding_discards_pending_trust(self):
        client, result = self.connect()
        peer = self.trust.peer_id("127.0.0.1", self.server.port)
        self.assertEqual(result, (True, None))
        client.disconnect()

        self.assertFalse(client.commit_peer_trust())
        self.assertEqual(client.phase, ConnectionPhase.DISCONNECTED)
        self.assertIsNone(self.trust.load(peer))

    def test_concurrent_disconnect_cannot_resurrect_connected_phase(self):
        client, result = self.connect()
        self.assertEqual(result, (True, None))
        disconnect_ready = threading.Event()
        begin_disconnect = threading.Event()
        disconnect_attempting = threading.Event()
        original_commit = self.trust.commit

        def disconnect_during_commit():
            disconnect_ready.set()
            begin_disconnect.wait(1)
            disconnect_attempting.set()
            client.disconnect()

        def blocking_commit(peer, fingerprint):
            begin_disconnect.set()
            self.assertTrue(disconnect_attempting.wait(1))
            original_commit(peer, fingerprint)

        self.trust.commit = blocking_commit
        disconnect_thread = threading.Thread(target=disconnect_during_commit)
        disconnect_thread.start()
        self.assertTrue(disconnect_ready.wait(1))

        commit_result = client.commit_peer_trust()

        disconnect_thread.join(1)

        self.assertFalse(disconnect_thread.is_alive())
        self.assertTrue(commit_result)
        self.assertFalse(client.connected)
        self.assertEqual(client.phase, ConnectionPhase.DISCONNECTED)

    def test_wrong_password_leaves_no_pin_and_server_accepts_a_later_client(self):
        bad, result = self.connect(password="wrong")
        peer = self.trust.peer_id("127.0.0.1", self.server.port)
        bad.disconnect()
        self.assertFalse(result[0])
        self.assertEqual(bad.phase, ConnectionPhase.DISCONNECTED)
        self.assertIsInstance(bad.last_error, IncorrectPassword)
        self.assertEqual(
            result[1],
            "Incorrect password. Check the password shown on the server and try again.",
        )
        self.assertIsNone(self.trust.load(peer))

    def test_wrong_password_candidate_cannot_disconnect_live_control_session(self):
        good, good_result = self.connect()
        try:
            self.assertEqual(good_result, (True, None))
            deadline = time.monotonic() + 1.0
            while not self.server.connected and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(self.server.connected)

            bad, bad_result = self.connect(password="wrong")
            try:
                self.assertFalse(bad_result[0])
                self.assertIsInstance(bad.last_error, IncorrectPassword)
                self.assertTrue(self.server.connected)
            finally:
                bad.disconnect()
        finally:
            good.disconnect()

    def test_control_listener_keeps_two_authenticated_connections(self):
        first, first_result = self.connect()
        second, second_result = self.connect()
        try:
            self.assertEqual(first_result, (True, None))
            self.assertEqual(second_result, (True, None))
            connections = getattr(self.server, "connections", {})
            self.assertEqual(
                set(connections),
                {
                    first.session_info["session_id"],
                    second.session_info["session_id"],
                },
            )
            self.assertTrue(first.connected)
            self.assertTrue(second.connected)
        finally:
            second.disconnect()
            first.disconnect()

    def test_third_control_candidate_waits_for_an_explicit_reject(self):
        first, first_result = self.connect()
        second, second_result = self.connect()
        pending_seen = threading.Event()
        server_pending_seen = threading.Event()
        finished = threading.Event()
        result = []
        third = NetworkClient(
            "secret",
            trust_store=self.trust,
            fingerprint_approval=lambda fingerprint, peer: True,
            auth_timeout=2.0,
            peer_identity="third-device",
            windows_name="ThirdPC",
        )
        third.register_callback(
            "candidate_pending",
            lambda data: pending_seen.set(),
        )
        self.server.register_callback(
            "candidate_pending",
            lambda data: server_pending_seen.set(),
        )
        try:
            self.assertEqual(first_result, (True, None))
            self.assertEqual(second_result, (True, None))
            third.connect(
                "127.0.0.1",
                self.server.port,
                lambda success, error: (
                    result.append((success, error)),
                    finished.set(),
                ),
            )
            self.assertTrue(pending_seen.wait(1))
            self.assertTrue(server_pending_seen.is_set())
            pending = self.coordinator.pending_candidate()
            self.assertIsNotNone(pending)

            self.coordinator.resolve_candidate(CandidateDecision.REJECT)

            self.assertTrue(finished.wait(1))
            self.assertFalse(result[0][0])
            self.assertIsNone(self.coordinator.pending_candidate())
            self.assertEqual(len(self.server.connections), 2)
        finally:
            third.disconnect()
            second.disconnect()
            first.disconnect()

    def test_selected_third_candidate_reports_admission_and_replaces_exact_session(self):
        first, first_result = self.connect()
        second, second_result = self.connect()
        pending_seen = threading.Event()
        admitted_seen = threading.Event()
        finished = threading.Event()
        result = []
        third = NetworkClient(
            "secret",
            trust_store=self.trust,
            fingerprint_approval=lambda fingerprint, peer: True,
            auth_timeout=2.0,
            peer_identity="third-device",
            windows_name="ThirdPC",
        )
        third.register_callback(
            "candidate_pending",
            lambda data: pending_seen.set(),
        )
        third.register_callback(
            "candidate_admitted",
            lambda data: admitted_seen.set(),
        )
        try:
            self.assertEqual(first_result, (True, None))
            self.assertEqual(second_result, (True, None))
            third.connect(
                "127.0.0.1",
                self.server.port,
                lambda success, error: (
                    result.append((success, error)),
                    finished.set(),
                ),
            )
            self.assertTrue(pending_seen.wait(1))
            pending = self.coordinator.pending_candidate()
            replacement = self.coordinator.resolve_candidate(
                CandidateDecision.REPLACE,
                replace_session_id=first.session_info["session_id"],
            )

            self.assertTrue(finished.wait(1))
            self.assertEqual(result, [(True, None)])
            self.assertTrue(admitted_seen.is_set())
            self.assertEqual(third.session_info["session_id"], replacement.session_id)
            self.assertEqual(third.session_info["slot"], 1)
            self.assertEqual(second.session_info["slot"], 2)
            self.assertEqual(
                set(self.server.connections),
                {second.session_info["session_id"], replacement.session_id},
            )
            self.assertFalse(first.connected)
        finally:
            third.disconnect()
            second.disconnect()
            first.disconnect()

    def test_refused_connection_is_actionable_and_does_not_expose_os_text(self):
        event = threading.Event()
        result = []
        client = NetworkClient("secret", connect_timeout=0.2)

        with patch(
            "app.network.socket.create_connection",
            side_effect=ConnectionRefusedError("private OS detail"),
        ):
            client.connect(
                "127.0.0.1",
                5000,
                lambda success, error: (
                    result.append((success, error)), event.set()
                ),
            )
            self.assertTrue(event.wait(2), "connection callback did not run")

        self.assertFalse(result[0][0])
        self.assertIsInstance(client.last_error, ServerUnavailable)
        self.assertEqual(
            result[0][1],
            "Could not reach the server. Check its address, port, and that Conduit is running.",
        )

    def test_declined_pairing_retains_typed_failure_without_a_pin(self):
        client, result = self.connect(approval=lambda fingerprint, peer: False)
        peer = self.trust.peer_id("127.0.0.1", self.server.port)
        self.assertFalse(result[0])
        self.assertEqual(client.phase, ConnectionPhase.FAILED)
        self.assertIsNotNone(client.last_error)
        self.assertIsNone(self.trust.load(peer))

        deadline = time.monotonic() + 2
        while self.server.connected and time.monotonic() < deadline:
            time.sleep(0.01)
        good, good_result = self.connect()
        try:
            self.assertEqual(good_result, (True, None))
        finally:
            good.disconnect()

    def test_stalled_tls_handshake_does_not_block_a_valid_client(self):
        stalled = socket.create_connection(("127.0.0.1", self.server.port), timeout=1)
        try:
            client, result = self.connect()
            try:
                self.assertEqual(result, (True, None))
            finally:
                client.disconnect()
        finally:
            stalled.close()

    def test_stalled_password_auth_does_not_block_a_valid_client(self):
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection(("127.0.0.1", self.server.port), timeout=1)
        stalled = context.wrap_socket(raw, server_hostname="127.0.0.1")
        try:
            client, result = self.connect()
            try:
                self.assertEqual(result, (True, None))
            finally:
                client.disconnect()
        finally:
            stalled.close()

    def test_changed_identity_requires_explicit_repair(self):
        peer = self.trust.peer_id("127.0.0.1", self.server.port)
        old_fingerprint = "0" * 64
        self.trust.commit(peer, old_fingerprint)
        client, result = self.connect()
        self.assertFalse(result[0])
        self.assertIsInstance(client.last_error, PeerIdentityChanged)
        self.assertEqual(self.trust.load(peer), old_fingerprint)

        self.assertTrue(self.trust.clear(peer))
        repaired, repaired_result = self.connect()
        try:
            self.assertEqual(repaired_result, (True, None))
            self.assertTrue(repaired.commit_peer_trust())
            self.assertEqual(
                self.trust.load(peer), repaired.peer_certificate_fingerprint()
            )
        finally:
            repaired.disconnect()

    def test_data_lane_rejects_another_source_without_consuming_token(self):
        data_server = NetworkServer(
            "secret",
            "127.0.0.1",
            0,
            role="data",
            coordinator=self.coordinator,
            identity=self.identity,
        )
        self.assertTrue(data_server.start())
        control_client, control_result = self.connect()
        wrong_client = None
        rightful_client = None
        try:
            self.assertEqual(control_result, (True, None))
            session = control_client.session_info
            fingerprint = control_client.peer_certificate_fingerprint()

            def connect_from_other_peer(address, timeout):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.bind(("127.0.0.2", 0))
                sock.connect(address)
                return sock

            wrong_client = NetworkClient(
                "unused",
                role="data",
                expected_fingerprint=fingerprint,
                lane_token=session["data_token"],
                session_id=session["session_id"],
                connect_timeout=1.0,
                handshake_timeout=1.0,
                auth_timeout=1.0,
            )
            wrong_client.peer_identity = control_client.peer_identity
            wrong_client.windows_name = control_client.windows_name
            with patch(
                "app.network.socket.create_connection",
                side_effect=connect_from_other_peer,
            ):
                wrong_result = []
                wrong_finished = threading.Event()
                wrong_client.connect(
                    "127.0.0.1",
                    data_server.port,
                    lambda success, error: (
                        wrong_result.append((success, error)),
                        wrong_finished.set(),
                    ),
                )
                self.assertTrue(wrong_finished.wait(5))
            self.assertFalse(wrong_result[0][0])

            rightful_client = NetworkClient(
                "unused",
                role="data",
                expected_fingerprint=fingerprint,
                lane_token=session["data_token"],
                session_id=session["session_id"],
                connect_timeout=1.0,
                handshake_timeout=1.0,
                auth_timeout=1.0,
            )
            rightful_client.peer_identity = control_client.peer_identity
            rightful_client.windows_name = control_client.windows_name
            rightful_finished = threading.Event()
            rightful_result = []
            rightful_client.connect(
                "127.0.0.1",
                data_server.port,
                lambda success, error: (
                    rightful_result.append((success, error)),
                    rightful_finished.set(),
                ),
            )
            self.assertTrue(rightful_finished.wait(5))
            self.assertEqual(rightful_result, [(True, None)])
        finally:
            if rightful_client is not None:
                rightful_client.disconnect()
            if wrong_client is not None:
                wrong_client.disconnect()
            control_client.disconnect()
            data_server.stop()

    def test_mac_trust_survives_ip_change_without_re_pairing_and_rejects_impostor(self):
        mac_addr = "B8:9A:2A:12:AD:9F"
        self.server.windows_name = "ParthPC"
        self.server.machine_id = "windows:parth-pc-1"

        # Simulate connecting via MAC-pinned identity on a fresh IP address.
        with patch("app.network.mac_for_ipv4", return_value=mac_addr):
            first_client, first_result = self.connect()
            self.assertEqual(first_result, (True, None))
            self.assertTrue(first_client.commit_peer_trust())
            self.assertEqual(
                first_client.session_info.get("server_windows_name"), "ParthPC"
            )
            self.assertEqual(
                first_client.session_info.get("server_mac_address"), mac_addr
            )
            real_fingerprint = first_client.peer_certificate_fingerprint()
            first_client.disconnect()

            # Wait until server drops old session slot cleanly.
            deadline = time.monotonic() + 2
            while self.server.connected and time.monotonic() < deadline:
                time.sleep(0.01)

            # Clear the raw IP trust to simulate connecting after a DHCP IP change.
            ip_peer = self.trust.peer_id("127.0.0.1", self.server.port)
            self.trust.clear(ip_peer)

            def fail_if_prompted(_fingerprint, _peer):
                raise AssertionError("Should not re-prompt for MAC-trusted server")

            second_client = NetworkClient(
                "secret",
                trust_store=self.trust,
                fingerprint_approval=fail_if_prompted,
                expected_mac=mac_addr,
                handshake_timeout=1.0,
                auth_timeout=1.0,
            )
            second_event = threading.Event()
            second_result = []
            second_client.connect(
                "127.0.0.1",
                self.server.port,
                lambda success, error: (second_result.append((success, error)), second_event.set()),
            )
            self.assertTrue(second_event.wait(3))
            self.assertEqual(second_result, [(True, None)])
            # Backfilled IP pin should also commit after lane binding.
            self.assertTrue(second_client.commit_peer_trust())
            self.assertEqual(
                self.trust.load(ip_peer), second_client.peer_certificate_fingerprint()
            )
            second_client.disconnect()

        # Impostor server presenting a different certificate for the same MAC fails closed.
        impostor_dir = tempfile.TemporaryDirectory()
        self.addCleanup(impostor_dir.cleanup)
        impostor_identity = IdentityStore(
            impostor_dir.name,
            legacy_root=False,
            protector=FakeProtector(),
        ).load_or_create()
        impostor_server = NetworkServer(
            "secret",
            "127.0.0.1",
            0,
            role="control",
            coordinator=SessionRegistry("secret"),
            identity=impostor_identity,
            handshake_timeout=0.3,
            auth_timeout=0.5,
        )
        # Seed matching MAC trust under impostor's port pointing to the real server's fingerprint.
        self.assertTrue(impostor_server.start())
        try:
            self.trust.commit(
                self.trust.mac_peer_id(mac_addr, impostor_server.port),
                real_fingerprint,
            )
            with patch("app.network.mac_for_ipv4", return_value=mac_addr):
                impostor_client = NetworkClient(
                    "secret",
                    trust_store=self.trust,
                    fingerprint_approval=lambda _f, _p: True,
                    expected_mac=mac_addr,
                    handshake_timeout=1.0,
                    auth_timeout=1.0,
                )
                imp_event = threading.Event()
                imp_result = []
                impostor_client.connect(
                    "127.0.0.1",
                    impostor_server.port,
                    lambda success, error: (imp_result.append((success, error)), imp_event.set()),
                )
                self.assertTrue(imp_event.wait(3))
                self.assertFalse(imp_result[0][0])
                self.assertIsInstance(impostor_client.last_error, PeerIdentityChanged)
        finally:
            impostor_server.stop()


if __name__ == "__main__":
    unittest.main()
