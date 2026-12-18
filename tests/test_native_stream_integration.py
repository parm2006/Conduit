"""Integration and lifecycle tests for the native real-time video streaming pipeline."""
import base64
import os
import secrets
import sys
import threading
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.native_streamer import (
    is_native_streaming_supported,
    NativeStreamerSender,
    NativeStreamerReceiver,
    STREAMER_EVENT_FIRST_FRAME,
    STREAMER_EVENT_NEED_KEYFRAME,
    STREAMER_EVENT_ERROR,
)
from app.remote_video import ServerVideoReceiver, fit_rect
from app.input_router import RemoteClient, LocalServer


class NativeStreamIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
            cls.root.withdraw()
            cls.canvas = tk.Canvas(cls.root, width=320, height=240)
            cls.canvas.pack()
            cls.root.update_idletasks()
            cls.test_hwnd = cls.canvas.winfo_id()
        except Exception:
            cls.root = None
            cls.test_hwnd = 0

    @classmethod
    def tearDownClass(cls):
        if cls.root is not None:
            try:
                cls.root.destroy()
            except Exception:
                pass

    def setUp(self):
        self.enterContext(patch('app.preferences.UserPreferences.video_compatibility', return_value=False))
        self.server_control_callbacks = {}
        self.client_control_callbacks = {}
        self.server_sent_messages = []
        self.client_sent_messages = []
        self.auto_ack_stream = True

        def mock_server_send(msg, session_id=None):
            self.server_sent_messages.append(msg)
            if msg.get("type") == "stream_start" and getattr(self, "auto_ack_stream", False):
                threading.Thread(
                    target=lambda: [cb({"stream_id": msg["stream_id"], "success": True})
                                   for cb in self.server_control_callbacks.get("stream_started", [])],
                    daemon=True,
                ).start()
            return True

        self.mock_server_control = SimpleNamespace(
            register_callback=lambda evt, cb: self.server_control_callbacks.setdefault(evt, []).append(cb),
            send_message=mock_server_send,
            authenticated=True,
        )
        self.mock_server_data = SimpleNamespace(
            register_callback=lambda evt, cb: None,
            authenticated=True,
        )
        self.selection = RemoteClient("session-1", "client-1", "display-1", (0, 0), "handoff-1")
        self.mock_server = SimpleNamespace(
            control_network=self.mock_server_control,
            data_network=self.mock_server_data,
            input_router=SimpleNamespace(state=self.selection, topology=SimpleNamespace(version=1)),
            routing_suspended=False,
        )

    def test_native_streaming_starts_and_stops_cleanly_via_control_lane(self):
        """1 & 2: Native stream starts, exchanges key over TLS, and stops cleanly."""
        if not is_native_streaming_supported() or not self.test_hwnd:
            self.skipTest("Hardware streaming DLL or window not available in environment")

        receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=self.test_hwnd, stream_port=54910)
        try:
            # Wait for receiver loop to send stream_start
            deadline = time.monotonic() + 1.0
            stream_start_msgs = []
            while time.monotonic() < deadline:
                stream_start_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start"]
                if stream_start_msgs:
                    break
                time.sleep(0.02)

            self.assertEqual(len(stream_start_msgs), 1)
            msg = stream_start_msgs[0]
            self.assertEqual(msg["session_id"], "session-1")
            self.assertEqual(msg["display_id"], "display-1")
            self.assertEqual(msg["udp_port"], 54910)
            key_bytes = base64.b64decode(msg["stream_key"])
            self.assertEqual(len(key_bytes), 32)

            # Simulate client acknowledging stream start
            stream_id = msg["stream_id"]
            for cb in self.server_control_callbacks.get("stream_started", []):
                cb({"stream_id": stream_id, "success": True})

            # Acknowledgment wakes a separate worker. Wait for it to commit
            # the active state before simulating a stall or stopping it.
            deadline = time.monotonic() + 1
            while not receiver.is_native_active() and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertTrue(receiver.is_native_active())

            # Stop receiver
            receiver.stop()
            self.assertFalse(receiver.is_native_active())

            # Cleanup belongs to the video worker; keep the window message
            # pump alive while DXGI finishes presenting and releases resources.
            deadline = time.monotonic() + 2.0
            while receiver._thread.is_alive() and time.monotonic() < deadline:
                self.root.update()
                receiver._thread.join(0.01)
            self.assertFalse(receiver._thread.is_alive())

            # Verify stream_stop was sent
            stream_stop_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_stop"]
            self.assertEqual(len(stream_stop_msgs), 1)
            self.assertEqual(stream_stop_msgs[0]["stream_id"], stream_id)
        finally:
            receiver.stop()

    def test_client_unauthenticated_rejects_stream_start(self):
        """12: Unauthenticated client cannot start native video stream."""
        from app.client import ConduitClient
        client = ConduitClient.__new__(ConduitClient)
        client.is_active = False # Inactive
        client.control_network = SimpleNamespace(authenticated=False, send_message=Mock())
        client._native_sender = None

        client.on_stream_start({
            "session_id": "session-1",
            "stream_id": "stream-1",
            "stream_key": base64.b64encode(b"K" * 32).decode("ascii"),
            "udp_port": 54911,
            "display_id": "display-1",
        })

        client.control_network.send_message.assert_called_once()
        args = client.control_network.send_message.call_args[0][0]
        self.assertFalse(args["success"])
        self.assertEqual(args["error"], "not_authenticated")
        self.assertIsNone(client._native_sender)

    def test_stream_key_validation_rejects_invalid_lengths(self):
        """13: Invalid or malformed stream keys are rejected."""
        from app.client import ConduitClient
        client = ConduitClient.__new__(ConduitClient)
        client.is_active = True
        client.control_network = SimpleNamespace(authenticated=True, send_message=Mock())
        client._native_sender = None

        # Key too short (16 bytes instead of 32)
        client.on_stream_start({
            "session_id": "session-1",
            "stream_id": "stream-1",
            "stream_key": base64.b64encode(b"short-key").decode("ascii"),
            "udp_port": 54912,
            "display_id": "display-1",
        })

        args = client.control_network.send_message.call_args[0][0]
        self.assertFalse(args["success"])
        self.assertIn("32 bytes", args["error"])

    def test_compatibility_mode_never_starts_udp(self):
        with patch('app.preferences.UserPreferences.video_compatibility', return_value=True):
            receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=1)
            try:
                deadline = time.monotonic() + 1
                while not self.server_sent_messages and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(self.server_sent_messages[0]['type'], 'remote_video_request')
            finally:
                receiver.stop()

    def test_native_init_failure_triggers_automatic_gdi_fallback(self):
        """8: If native receiver fails to start, falls back to GDI/JPEG cleanly."""
        # viewport_hwnd=None forces native failure
        receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=None)
        try:
            self.assertFalse(receiver.is_native_active())
            deadline = time.monotonic() + 1.0
            gdi_requests = []
            while time.monotonic() < deadline:
                gdi_requests = [m for m in self.server_sent_messages if m.get("type") == "remote_video_request"]
                if gdi_requests:
                    break
                time.sleep(0.02)
            self.assertGreaterEqual(len(gdi_requests), 1)
        finally:
            receiver.stop()

    def test_one_frame_then_stall_requests_recovery_before_fallback(self):
        with patch('app.native_streamer.is_native_streaming_supported', return_value=True), patch(
                'app.native_streamer.NativeStreamerReceiver') as native, patch(
                'app.remote_video.FIRST_NATIVE_FRAME_TIMEOUT', 0.25), patch(
                'app.remote_video.NATIVE_FALLBACK_TIMEOUT', 0.35), patch(
                'app.remote_video.KEYFRAME_RETRY_AFTER', 0.12), patch(
                'app.remote_video.KEYFRAME_RETRY_INTERVAL', 0.15):
            native.return_value.get_frame_count.return_value = 1
            receiver = ServerVideoReceiver(self.mock_server, (1920, 1080), viewport_hwnd=1)
            try:
                deadline = time.monotonic() + 2
                while not receiver.native_picture_ready(self.selection) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(receiver.native_picture_ready(self.selection))
                while time.monotonic() < deadline:
                    self.assertFalse(receiver.stalled())
                    types = [message['type'] for message in self.server_sent_messages]
                    if 'remote_video_request' in types:
                        break
                    time.sleep(.01)
                self.assertLess(types.index('stream_keyframe_request'), types.index('stream_stop'))
                self.assertLess(types.index('stream_stop'), types.index('remote_video_request'))
                self.assertFalse(receiver.native_picture_ready(self.selection))
                self.assertEqual(self.server_sent_messages[-1]['max_width'], 1440)
            finally:
                receiver.stop()
                receiver._thread.join(1)

    def test_native_runtime_stall_triggers_fallback_without_crash(self):
        """9 & 10: If native stream stops delivering frames, falls back to GDI/JPEG."""
        if not is_native_streaming_supported() or not self.test_hwnd:
            self.skipTest("Hardware streaming DLL not available in environment")

        with patch('app.remote_video.FIRST_NATIVE_FRAME_TIMEOUT', 0.25), patch(
                'app.remote_video.NATIVE_FALLBACK_TIMEOUT', 0.35), patch(
                'app.remote_video.KEYFRAME_RETRY_AFTER', 0.12), patch(
                'app.remote_video.KEYFRAME_RETRY_INTERVAL', 0.15):
            receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=self.test_hwnd, stream_port=54914)
            try:
                # Wait for stream_start
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    if any(m.get("type") == "stream_start" for m in self.server_sent_messages):
                        break
                    time.sleep(0.02)

                stream_start_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start"]
                self.assertEqual(len(stream_start_msgs), 1)
                stream_id = stream_start_msgs[0]["stream_id"]

                for cb in self.server_control_callbacks.get("stream_started", []):
                    cb({"stream_id": stream_id, "success": True})

                # Acknowledgment wakes a separate worker. Wait for it to commit
                # the active state before simulating a stall or stopping it.
                deadline = time.monotonic() + 1
                while not receiver.is_native_active() and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertTrue(receiver.is_native_active())

                # Native recovery starts before the GUI watchdog returns control.
                receiver.last_frame_at = time.monotonic() - .85
                self.assertFalse(receiver.stalled())

                # Wait for receiver loop to detect stall and fall back
                deadline = time.monotonic() + 1.0
                gdi_requests = []
                while time.monotonic() < deadline:
                    gdi_requests = [m for m in self.server_sent_messages if m.get("type") == "remote_video_request"]
                    if gdi_requests:
                        break
                    time.sleep(0.02)

                self.assertFalse(receiver.is_native_active())
                self.assertGreater(receiver._fallback_sessions[self.selection.session_id], time.monotonic())
                self.assertEqual(len([m for m in self.server_sent_messages if m.get("type") == "stream_start"]), 1)
                self.assertGreaterEqual(len(gdi_requests), 1)
            finally:
                receiver.stop()

    def test_keyframe_request_flow_on_packet_corruption(self):
        """7 & 11: Decoder packet loss signals STREAMER_EVENT_NEED_KEYFRAME and sends control message."""
        if not is_native_streaming_supported() or not self.test_hwnd:
            self.skipTest("Hardware streaming DLL not available in environment")

        receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=self.test_hwnd, stream_port=54915)
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if any(m.get("type") == "stream_start" for m in self.server_sent_messages):
                    break
                time.sleep(0.02)

            stream_start_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start"]
            self.assertEqual(len(stream_start_msgs), 1)
            stream_id = stream_start_msgs[0]["stream_id"]

            for cb in self.server_control_callbacks.get("stream_started", []):
                cb({"stream_id": stream_id, "success": True})

            # Simulate receiver callback firing NEED_KEYFRAME
            receiver._native_receiver._on_event(STREAMER_EVENT_NEED_KEYFRAME, "Need IDR")

            kf_requests = [m for m in self.server_sent_messages if m.get("type") == "stream_keyframe_request"]
            self.assertGreaterEqual(len(kf_requests), 1)
            self.assertEqual(kf_requests[0]["session_id"], "session-1")
            self.assertEqual(kf_requests[0]["stream_id"], stream_id)
        finally:
            receiver.stop()

    def test_monitor_display_change_switches_stream(self):
        """5 & 6: Changing active monitor stops previous stream and re-targets."""
        if not is_native_streaming_supported() or not self.test_hwnd:
            self.skipTest("Hardware streaming DLL not available in environment")

        receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=self.test_hwnd, stream_port=54916)
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if any(m.get("type") == "stream_start" for m in self.server_sent_messages):
                    break
                time.sleep(0.02)

            first_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start"]
            self.assertEqual(len(first_msgs), 1)
            first_stream_id = first_msgs[0]["stream_id"]
            self.assertEqual(first_msgs[0]["display_id"], "display-1")

            # Acknowledge first stream
            for cb in self.server_control_callbacks.get("stream_started", []):
                cb({"stream_id": first_stream_id, "success": True})

            # Switch monitor to display-2
            new_selection = RemoteClient("session-1", "client-1", "display-2", (0, 0), "handoff-2")
            self.mock_server.input_router.state = new_selection

            # Wait for loop to pick up new selection and send stream_start for display-2
            deadline = time.monotonic() + 1.5
            second_msgs = []
            while time.monotonic() < deadline:
                second_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start" and m.get("display_id") == "display-2"]
                if second_msgs:
                    break
                time.sleep(0.02)

            # Old stream must be stopped
            stop_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_stop"]
            self.assertGreaterEqual(len(stop_msgs), 1)
            self.assertEqual(stop_msgs[0]["stream_id"], first_stream_id)

            # New stream must be started for display-2
            self.assertEqual(len(second_msgs), 1)
        finally:
            receiver.stop()

    def test_cursor_return_to_local_stops_native_stream(self):
        """3 & 4: When cursor returns to LocalServer, stream stops cleanly."""
        if not is_native_streaming_supported() or not self.test_hwnd:
            self.skipTest("Hardware streaming DLL not available in environment")

        receiver = ServerVideoReceiver(self.mock_server, (640, 480), viewport_hwnd=self.test_hwnd, stream_port=54917)
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if any(m.get("type") == "stream_start" for m in self.server_sent_messages):
                    break
                time.sleep(0.02)

            stream_start_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start"]
            self.assertEqual(len(stream_start_msgs), 1)
            stream_id = stream_start_msgs[0]["stream_id"]

            for cb in self.server_control_callbacks.get("stream_started", []):
                cb({"stream_id": stream_id, "success": True})

            # Acknowledgment wakes a separate worker. Wait for it to commit
            # the active state before simulating a stall or stopping it.
            deadline = time.monotonic() + 1
            while not receiver.is_native_active() and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertTrue(receiver.is_native_active())

            # Cursor returns to server
            self.mock_server.input_router.state = LocalServer("server", (50, 50))

            deadline = time.monotonic() + 1.0
            stop_msgs = []
            while time.monotonic() < deadline:
                stop_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_stop"]
                if stop_msgs:
                    break
                time.sleep(0.02)

            self.assertFalse(receiver.is_native_active())
            self.assertEqual(len(stop_msgs), 1)
            self.assertEqual(stop_msgs[0]["stream_id"], stream_id)
        finally:
            receiver.stop()


    def test_stream_start_rejects_invalid_udp_port_and_mismatched_server_ip(self):
        from app.client import ConduitClient

        sock = SimpleNamespace(getpeername=lambda: ("192.168.1.10", 28903))
        client = ConduitClient.__new__(ConduitClient)
        client.is_active = True
        client.control_network = SimpleNamespace(
            authenticated=True,
            sock=sock,
            send_message=Mock(),
        )
        client._native_sender = None
        client.display_group = None
        valid_key = base64.b64encode(b"K" * 32).decode("ascii")

        with patch("app.native_streamer.is_native_streaming_supported", return_value=True), patch(
            "app.native_streamer.NativeStreamerSender"
        ) as sender_cls:
            for bad_port in (0, 70000, True):
                client.control_network.send_message.reset_mock()
                client.on_stream_start({
                    "session_id": "session-1",
                    "stream_id": "stream-1",
                    "stream_key": valid_key,
                    "udp_port": bad_port,
                    "server_ip": "192.168.1.10",
                    "display_id": "display-1",
                })
                args = client.control_network.send_message.call_args[0][0]
                self.assertFalse(args["success"])
                self.assertEqual(args["error"], "invalid udp_port")

            client.control_network.send_message.reset_mock()
            client.on_stream_start({
                "session_id": "session-1",
                "stream_id": "stream-2",
                "stream_key": valid_key,
                "udp_port": 28906,
                "server_ip": "192.168.1.99",
                "display_id": "display-1",
            })
            args = client.control_network.send_message.call_args[0][0]
            self.assertFalse(args["success"])
            self.assertEqual(args["error"], "stream target must match authenticated server")
            sender_cls.assert_not_called()

    def test_stream_start_advertises_viewport_and_fec_and_client_applies_live_bitrate(self):
        from app.client import ConduitClient

        receiver = ServerVideoReceiver(self.mock_server, (1620, 1080), viewport_hwnd=self.test_hwnd, stream_port=54918)
        try:
            deadline = time.monotonic() + 1.0
            stream_start_msgs = []
            while time.monotonic() < deadline:
                stream_start_msgs = [m for m in self.server_sent_messages if m.get("type") == "stream_start"]
                if stream_start_msgs:
                    break
                time.sleep(0.02)
            self.assertEqual(len(stream_start_msgs), 1)
            msg = stream_start_msgs[0]
            self.assertEqual(msg["max_width"], 1620)
            self.assertEqual(msg["max_height"], 1080)
            self.assertTrue(msg["fec"])
        finally:
            receiver.stop()

        client = ConduitClient.__new__(ConduitClient)
        client.is_active = True
        client.control_network = SimpleNamespace(authenticated=True, send_message=Mock())
        client._native_sender = Mock()
        client._native_sender.set_bitrate.return_value = True
        client._native_stream_id = "s-1"
        self.assertTrue(client.on_stream_bitrate({"stream_id": "s-1", "bitrate_kbps": 6500}))
        client._native_sender.set_bitrate.assert_called_once_with(6500)
        self.assertFalse(client.on_stream_bitrate({"stream_id": "wrong", "bitrate_kbps": 6500}))
        self.assertFalse(client.on_stream_bitrate({"stream_id": "s-1", "bitrate_kbps": 10}))


if __name__ == "__main__":
    unittest.main()
