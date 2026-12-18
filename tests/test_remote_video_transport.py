"""Exercise real paired TLS lanes; use deterministic pixels instead of a desktop."""
import gc
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from PIL import Image

from app.crypto import IdentityStore
from app.display_topology import Display, MachineDisplayGroup, NativeRect
from app.input_router import RemoteClient, LocalServer
from app.network import NetworkClient, NetworkServer
from app.remote_video import ClientVideoCapture, ServerVideoReceiver
from app.session import SessionRegistry
from app.trust import PeerTrustStore
from test_security_full_session import FakeProtector, connect_network


class VideoTransportTests(unittest.TestCase):
    def test_frames_cross_paired_tls_and_stop_when_control_returns_local(self):
        self._exercise_transport(False)

    def test_native_ack_without_pixels_recovers_over_paired_tls(self):
        self._exercise_transport(True)

    def test_stalled_picture_retries_at_lower_rate_after_jpeg(self):
        self.enterContext(patch('app.remote_video.NATIVE_RETRY_DELAY', .25))
        self._exercise_transport(True, recover=True)

    def _exercise_transport(self, silent_native, recover=False):
        gc.collect()
        with tempfile.TemporaryDirectory() as root:
            identity = IdentityStore(root + '/identity', legacy_root=False, protector=FakeProtector()).load_or_create()
            registry = SessionRegistry('video-test')
            control = NetworkServer('video-test', '127.0.0.1', 0, role='control', coordinator=registry, identity=identity)
            data = NetworkServer('video-test', '127.0.0.1', 0, role='data', coordinator=registry, identity=identity)
            trust = PeerTrustStore(root + '/trust', protector=FakeProtector())
            peer_control = NetworkClient('video-test', role='control', trust_store=trust,
                                         fingerprint_approval=lambda *_: True, peer_identity='client')
            peer_data = receiver = None
            try:
                self.assertTrue(control.start())
                self.assertTrue(data.start())
                self.assertEqual(connect_network(peer_control, '127.0.0.1', control.port), (True, None))
                session = peer_control.session_info
                peer_data = NetworkClient('', role='data', trust_store=trust,
                                          expected_fingerprint=peer_control.peer_certificate_fingerprint(),
                                          lane_token=session['data_token'], session_id=session['session_id'],
                                          peer_identity='client')
                self.assertEqual(connect_network(peer_data, '127.0.0.1', data.port), (True, None))
                display = Display('screen', NativeRect(0, 0, 64, 48), 100, 0, True)
                client = SimpleNamespace(is_active=True, data_network=peer_data,
                                         display_group=MachineDisplayGroup('client', 'Client', (display,)),
                                         active_topology_config={'destination_display_id': 'screen',
                                                                 'handoff_id': 'acknowledged', 'topology_version': 1})
                captures = []
                def capture(rect):
                    captures.append(rect)
                    return Image.new('RGB', (64, 48), '#2470b0'), (.5, .5)
                producer = ClientVideoCapture(client, capture=capture)
                requests = []
                def respond(message):
                    requests.append(message)
                    if silent_native and not recover and len(requests) == 1:
                        return  # Simulate the first JPEG request timing out after the stall.
                    producer.request(message)
                peer_control.register_callback('remote_video_request', respond)
                router = SimpleNamespace(state=RemoteClient(session['session_id'], 'client', 'screen', (3, 20), 'acknowledged'),
                                         topology=SimpleNamespace(version=1))
                server = SimpleNamespace(input_router=router, data_network=data, control_network=control)
                attempts = []
                if silent_native:
                    def acknowledge(message):
                        attempts.append(message)
                        peer_control.send_message(dict(type='stream_started', success=True,
                                                       stream_id=message['stream_id']))
                    peer_control.register_callback('stream_start', acknowledge)
                    native = self.enterContext(patch('app.native_streamer.NativeStreamerReceiver'))
                    native.return_value.get_frame_count.return_value = 0
                    if recover:
                        native.return_value.get_frame_count.side_effect = lambda: len(attempts)
                    self.enterContext(patch('app.native_streamer.is_native_streaming_supported', return_value=True))
                    self.enterContext(patch('app.preferences.UserPreferences.video_compatibility', return_value=False))
                    self.enterContext(patch('app.remote_video.FIRST_NATIVE_FRAME_TIMEOUT', 0.25))
                    self.enterContext(patch('app.remote_video.NATIVE_FALLBACK_TIMEOUT', 0.35))
                    self.enterContext(patch('app.remote_video.KEYFRAME_RETRY_AFTER', 0.12))
                    self.enterContext(patch('app.remote_video.KEYFRAME_RETRY_INTERVAL', 0.15))
                    self.enterContext(patch('app.remote_video.FRAME_TIMEOUT', 0.45))
                    self.enterContext(patch('app.remote_video.JPEG_INITIAL_TIMEOUT', 0.55))
                receiver = ServerVideoReceiver(server, (128, 96), viewport_hwnd=1 if silent_native else None)
                frame = None
                deadline = time.monotonic() + 3
                while frame is None and time.monotonic() < deadline:
                    self.assertFalse(receiver.stalled())
                    if receiver.is_native_active() and not recover:
                        self.assertEqual(receiver.last_frame_at, 0)
                    frame = receiver.take_frame()
                    time.sleep(.01)
                self.assertIsNotNone(frame)
                self.assertEqual(frame[1].size, (128, 96))
                self.assertEqual(frame[2], (0, 0))
                self.assertTrue(captures)
                self.assertFalse(receiver.stalled())
                if recover:
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and not receiver.native_picture_ready(router.state):
                        self.assertFalse(receiver.stalled())
                        time.sleep(.01)
                    self.assertTrue(receiver.native_picture_ready(router.state))
                    self.assertEqual(len(attempts), 2)
                    self.assertNotEqual(attempts[0]['stream_id'], attempts[1]['stream_id'])
                    self.assertEqual(attempts[1]['fps'], 30)
                    self.assertLess(attempts[1]['bitrate_kbps'], attempts[0]['bitrate_kbps'])
                    self.assertTrue(requests[0]['compact'])
                    return
                if silent_native:
                    self.assertEqual(len(attempts), 1)
                    native.return_value.stop.assert_called_once()
                    self.assertGreaterEqual(len(requests), 2)
                    self.assertTrue(requests[1]['compact'])
                    client.active_topology_config['handoff_id'] = 'again'
                    router.state = RemoteClient(session['session_id'], 'client', 'screen', (3, 20), 'again')
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        next_frame = receiver.take_frame()
                        if next_frame and next_frame[0] == router.state:
                            break
                        time.sleep(.01)
                    else:
                        self.fail('No picture on the second crossing')
                    self.assertEqual(len(attempts), 1)
                client.is_active = False
                router.state = LocalServer('server-primary', (100, 100))
                time.sleep(.1)
                count = len(captures)
                time.sleep(.15)
                self.assertEqual(len(captures), count)
                self.assertIsNone(receiver.take_frame())
            finally:
                if receiver:
                    receiver.stop()
                if peer_data:
                    peer_data.disconnect()
                peer_control.disconnect()
                data.stop()
                control.stop()
