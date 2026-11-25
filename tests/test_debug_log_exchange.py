# TEMPORARY DEBUG INSTRUMENTATION: unit tests for peer log exchange
import logging
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.debug_log_exchange import (
    DebugLogExchangeManager,
    build_debug_log_message,
    compress_log_bytes,
    decompress_log_bytes,
    read_session_log_bytes,
)


class DebugLogExchangeTests(unittest.TestCase):
    def test_slice_and_compress_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "conduit.log"
            prefix = b"A" * 500
            session = b"SESSION_START\n" + (b"B" * 400) + b"\nSESSION_END\n"
            log_path.write_bytes(prefix + session)

            # With preamble=64 from offset=500, includes tail of prefix + full session
            sliced = read_session_log_bytes(
                log_path,
                start_offset=len(prefix),
                preamble_bytes=64,
                max_bytes=4096,
            )
            self.assertEqual(sliced, prefix[-64:] + session)

            # Rotation fallback: start_offset larger than file size reads full/tail
            rotated = read_session_log_bytes(
                log_path,
                start_offset=999999,
                preamble_bytes=64,
                max_bytes=4096,
            )
            self.assertEqual(rotated, prefix + session)

            # Max bytes truncation preserves session head + tail when start_offset > 0
            big_path = Path(tmp) / "big.log"
            big_payload = b"HEAD_START_" + (b"X" * 20000) + b"_TAIL_END"
            big_path.write_bytes(big_payload)
            capped = read_session_log_bytes(
                big_path,
                start_offset=1,
                preamble_bytes=1,
                max_bytes=12000,
            )
            self.assertLessEqual(len(capped), 12000)
            self.assertTrue(capped.startswith(b"HEAD_START_"))
            self.assertTrue(capped.endswith(b"_TAIL_END"))

            encoded = compress_log_bytes(sliced)
            self.assertEqual(decompress_log_bytes(encoded), sliced)
            self.assertEqual(decompress_log_bytes("not-valid-base64!"), b"")

    def test_two_way_exchange_saves_both_sides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv_root = root / "server_appdata"
            cli_root = root / "client_appdata"
            srv_launch = root / "server_launch"
            cli_launch = root / "client_launch"
            for directory in (srv_root, cli_root, srv_launch, cli_launch):
                directory.mkdir(parents=True, exist_ok=True)

            (srv_root / "conduit.log").write_text("SERVER_PREAMBLE\n", encoding="utf-8")
            (cli_root / "conduit.log").write_text("CLIENT_PREAMBLE\n", encoding="utf-8")
            (srv_launch / "full-1.stdout.log").write_text("server stdout\n", encoding="utf-8")
            (srv_launch / "full-1.stderr.log").write_text("server stderr\n", encoding="utf-8")
            (cli_launch / "full-2.stdout.log").write_text("client stdout\n", encoding="utf-8")
            (cli_launch / "full-2.stderr.log").write_text("client stderr\n", encoding="utf-8")

            srv_mgr = DebugLogExchangeManager(
                role="server",
                machine_id="srv-id",
                log_root=srv_root,
                launcher_log_dir=srv_launch,
                hostname="DESKTOP-SRV",
            )
            cli_mgr = DebugLogExchangeManager(
                role="client",
                machine_id="cli-id",
                log_root=cli_root,
                launcher_log_dir=cli_launch,
                hostname="LAPTOP-CLI",
            )
            srv_mgr.mark_session_start()
            cli_mgr.mark_session_start()

            with (srv_root / "conduit.log").open("a", encoding="utf-8") as fh:
                fh.write("SERVER_SESSION_EVENT\n")
            with (cli_root / "conduit.log").open("a", encoding="utf-8") as fh:
                fh.write("CLIENT_SESSION_EVENT\n")

            def deliver_to_client(msg):
                threading.Thread(
                    target=lambda: cli_mgr.handle_incoming(
                        msg, send_reply=deliver_to_server
                    ),
                    daemon=True,
                ).start()
                return True

            def deliver_to_server(msg):
                threading.Thread(
                    target=lambda: srv_mgr.handle_incoming(
                        msg, send_reply=deliver_to_client
                    ),
                    daemon=True,
                ).start()
                return True

            saved_on_server = srv_mgr.initiate_exchange(
                targets=[("cli-1", deliver_to_client, True)],
                reason="server_stopping",
                timeout=2.0,
            )
            self.assertEqual(len(saved_on_server), 1)
            srv_bundle = saved_on_server[0]
            self.assertIn("CLIENT_SESSION_EVENT", (srv_bundle / "peer_conduit.log").read_text(encoding="utf-8"))
            self.assertIn("client stdout", (srv_bundle / "peer_stdout.log").read_text(encoding="utf-8"))
            self.assertIn("client stderr", (srv_bundle / "peer_stderr.log").read_text(encoding="utf-8"))
            self.assertIn("SERVER_SESSION_EVENT", (srv_bundle / "local_conduit.log").read_text(encoding="utf-8"))
            self.assertIn("server stdout", (srv_bundle / "local_stdout.log").read_text(encoding="utf-8"))
            self.assertTrue((srv_bundle / "meta.json").is_file())

            cli_bundles = list((cli_root / "peer_logs").iterdir())
            self.assertEqual(len(cli_bundles), 1)
            cli_bundle = cli_bundles[0]
            self.assertIn("SERVER_SESSION_EVENT", (cli_bundle / "peer_conduit.log").read_text(encoding="utf-8"))
            self.assertIn("CLIENT_SESSION_EVENT", (cli_bundle / "local_conduit.log").read_text(encoding="utf-8"))

    def test_initiate_exchange_does_not_wait_on_mock_transport(self):
        mock_net = MagicMock()
        self.assertFalse(DebugLogExchangeManager.is_live_transport(mock_net))

    def test_initiate_exchange_times_out_cleanly_when_peer_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = DebugLogExchangeManager(
                role="server",
                machine_id="srv",
                log_root=root,
                launcher_log_dir=root,
            )
            saved = mgr.initiate_exchange(
                targets=[("silent", lambda _msg: True, True)],
                reason="timeout_test",
                timeout=0.1,
            )
            self.assertEqual(saved, [])
            self.assertEqual(mgr._pending_events, {})

    def test_build_debug_log_message_handles_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            msg = build_debug_log_message(
                exchange_id="abc123",
                reply_requested=True,
                role="client",
                machine_id="cid",
                reason="test",
                log_root=Path(tmp) / "missing_root",
                launcher_log_dir=Path(tmp) / "missing_launch",
                hostname="HOST",
            )
            self.assertEqual(msg["type"], "debug_log_exchange")
            self.assertEqual(msg["conduit_log_z"], "")
            self.assertEqual(msg["stdout_log_z"], "")

    def test_server_and_client_register_debug_log_exchange(self):
        with patch("app.server.load_identity", return_value=MagicMock()), patch(
            "app.server.NetworkServer"
        ), patch("app.server.FileLaneServer"):
            from app.server import ConduitServer

            server = ConduitServer("pw")
            server.control_network.register_callback.assert_any_call(
                "debug_log_exchange",
                server.on_debug_log_exchange,
            )
            self.assertEqual(server.exchange_debug_logs_before_close(), [])

        with patch("app.client.PeerTrustStore"), patch(
            "app.client.NetworkClient"
        ), patch("app.client.FileLaneClient"):
            from app.client import ConduitClient

            client = ConduitClient("pw")
            client.control_network.register_callback.assert_any_call(
                "debug_log_exchange",
                client.on_debug_log_exchange,
            )
            self.assertEqual(client.exchange_debug_logs_before_close(), [])


if __name__ == "__main__":
    unittest.main()
