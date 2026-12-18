import base64
import importlib.util
import unittest
from io import BytesIO
from types import SimpleNamespace
import threading
from PIL import Image


class RemoteVideoTests(unittest.TestCase):
    def test_replacement_waits_for_previous_cleanup_without_blocking_gui(self):
        from unittest.mock import Mock
        receiver = self.receiver()
        receiver._previous_cleanup = threading.Event()
        receiver._run_loop = Mock()
        receiver._stop_native = Mock()
        worker = threading.Thread(target=receiver._run, daemon=True)
        worker.start()
        try:
            receiver._run_loop.assert_not_called()
            receiver.stop()
            # Even canceled replacements preserve the cleanup chain so a
            # third viewer cannot overtake the first receiver's port release.
            self.assertTrue(worker.is_alive())
        finally:
            receiver._previous_cleanup.set()
            worker.join(1)
        self.assertFalse(worker.is_alive())
        receiver._stop_native.assert_called_once_with()

    def test_gui_resize_and_stop_never_call_native_renderer(self):
        from unittest.mock import Mock
        receiver = self.receiver()
        receiver._latest = None
        native = receiver._native_receiver = Mock()
        receiver._native_stream_id = None
        receiver.resize(800, 600)
        receiver.stop()
        native.resize.assert_not_called()
        native.stop.assert_not_called()
        self.assertTrue(receiver._stop.is_set())
        self.assertEqual(receiver.viewport, (800, 600))

    def test_video_worker_applies_latest_resize_and_cleans_up_on_exit(self):
        from unittest.mock import Mock
        receiver = self.receiver()
        receiver._native_receiver = Mock()
        receiver.resize(800, 600)
        receiver.resize(1024, 768)
        receiver._apply_native_resize()
        receiver._native_receiver.resize.assert_called_once_with(1024, 768)
        receiver._apply_native_resize()
        receiver._native_receiver.resize.assert_called_once()
        receiver._run_loop = Mock(side_effect=RuntimeError('worker failed'))
        receiver._stop_native = Mock()
        with self.assertRaises(RuntimeError):
            receiver._run()
        receiver._stop_native.assert_called_once_with()

    def test_repeat_frame_requires_matching_digest_and_cursor_mode(self):
        from app.display_topology import NativeRect
        from unittest.mock import patch
        video = self.module()
        sent = []
        lane = SimpleNamespace(authenticated=True, send_message=sent.append)
        display = SimpleNamespace(enabled=True, rect=NativeRect(0, 0, 64, 48))
        client = SimpleNamespace(is_active=True, data_network=lane,
            display_group=SimpleNamespace(display=lambda _: display),
            active_topology_config=dict(destination_display_id='d', handoff_id='h', topology_version=1))
        producer = video.ClientVideoCapture(client)
        request = dict(request_id='1', display_id='d', handoff_id='h', topology_version=1,
                       max_width=64, max_height=48, previous_digest=None, client_cursor=False)
        image = Image.new('RGB', (64, 48))
        with patch('app.windows_capture.capture_monitor', return_value=(image, (.5, .5))) as capture:
            producer._produce(request, lane, 0)
            capture.assert_called_with(display.rect, draw_cursor=False)
            self.assertIn('jpeg', sent[0])
            request.update(previous_digest=sent[0]['digest'], request_id='2')
            producer._produce(request, lane, 0)
            self.assertEqual(sent[1]['repeat'], sent[0]['digest'])
            self.assertNotIn('jpeg', sent[1])
            request.update(client_cursor=True, request_id='3')
            image.putpixel((1, 2), (255, 255, 255))
            producer._produce(request, lane, 0)
            capture.assert_called_with(display.rect, draw_cursor=True)
            self.assertIn('jpeg', sent[2])
            self.assertNotEqual(sent[2]['digest'], sent[0]['digest'])
            producer.cancel()
            producer._produce(request, lane, 0)
            self.assertEqual(len(sent), 3)

    def test_monitor_handoff_during_capture_serves_newest_request(self):
        video = self.module()
        from app.display_topology import NativeRect
        from unittest.mock import Mock
        entered, release, delivered = threading.Event(), threading.Event(), threading.Event()
        sent = []
        lane = SimpleNamespace(authenticated=True, send_message=lambda frame: (sent.append(frame), delivered.set()))
        client = SimpleNamespace(is_active=True, data_network=lane, display_group=SimpleNamespace(
            display=lambda _: SimpleNamespace(enabled=True, rect=NativeRect(0, 0, 32, 24))),
            active_topology_config={'destination_display_id': 'first', 'handoff_id': 'first-ack', 'topology_version': 1})
        calls = []
        def capture(_rect):
            calls.append(True)
            if len(calls) == 1:
                entered.set()
                release.wait(2)
            return Image.new('RGB', (32, 24)), (.5, .5)
        producer = video.ClientVideoCapture(client, capture)
        request = dict(request_id='first-request', display_id='first', handoff_id='first-ack',
                       topology_version=1, max_width=32, max_height=24)
        try:
            self.assertTrue(producer.request(request))
            self.assertTrue(entered.wait(1))
            client.active_topology_config.update(destination_display_id='second', handoff_id='second-ack')
            self.assertTrue(producer.request(dict(request, request_id='second-request',
                                                 display_id='second', handoff_id='second-ack')))
            release.set()
            self.assertTrue(delivered.wait(1))
            self.assertEqual([frame['request_id'] for frame in sent], ['second-request'])
        finally:
            release.set()
            producer.cancel()

    def receiver(self):
        video = self.module()
        from app.input_router import RemoteClient
        selection = RemoteClient('session', 'client', 'display', (3, 40), 'handoff')
        receiver = video.ServerVideoReceiver.__new__(video.ServerVideoReceiver)
        receiver._lock = threading.Lock()
        receiver._stop = threading.Event()
        receiver._wake = threading.Event()
        receiver.server = SimpleNamespace(input_router=SimpleNamespace(state=selection))
        receiver._expected = ('request', selection, 10)
        receiver._incoming = None
        receiver.selection = selection
        receiver.started_at = 10
        receiver.last_frame_at = 10.5
        receiver.failed_selection = None
        return receiver

    def test_foreign_or_stale_frames_cannot_refresh_stream(self):
        receiver = self.receiver()
        frame = dict(session_id='session', peer_identity='client', request_id='request',
                     handoff_id='handoff', display_id='display')
        for key in frame:
            self.assertFalse(receiver.receive(dict(frame, **{key: 'wrong'})))
            self.assertIsNone(receiver._incoming)
        self.assertTrue(receiver.receive(frame))
        receiver._stop.set()
        self.assertFalse(receiver.receive(frame))

    def test_watchdog_uses_fresh_frames_and_only_current_remote_owner(self):
        receiver = self.receiver()
        self.assertFalse(receiver.stalled(16.4))
        self.assertTrue(receiver.stalled(16.5))
        from app.input_router import LocalServer
        receiver.server.input_router.state = LocalServer('server', (20, 20))
        self.assertFalse(receiver.stalled(30))

    def test_fallback_jpeg_uses_lanczos_444_subsampling_and_crisp_dimensions(self):
        from unittest.mock import patch
        from PIL import Image, JpegImagePlugin
        from app.display_topology import Display, MachineDisplayGroup, NativeRect

        video = self.module()
        self.assertEqual(video.JPEG_MAX_WIDTH, 1920)
        self.assertEqual(video.JPEG_MAX_HEIGHT, 1200)
        self.assertEqual(video.JPEG_COMPACT_MAX_WIDTH, 1440)
        self.assertEqual(video.JPEG_COMPACT_MAX_HEIGHT, 900)

        sent = []
        source = Image.new('RGB', (2560, 1440), '#1f4e78')
        client = SimpleNamespace(
            is_active=True,
            display_group=MachineDisplayGroup(
                'client', 'Client',
                (Display('screen', NativeRect(0, 0, 2560, 1440), 100, 0, True),),
            ),
            active_topology_config={
                'destination_display_id': 'screen',
                'handoff_id': 'h1',
                'topology_version': 1,
            },
        )
        lane = SimpleNamespace(authenticated=True, send_message=lambda msg: sent.append(msg))
        client.data_network = lane
        capture = video.ClientVideoCapture(client, capture=lambda _rect: (source.copy(), (0.5, 0.5)))

        resize_calls = []
        save_calls = []
        orig_resize = Image.Image.resize
        orig_save = Image.Image.save

        def tracked_resize(img, size, resample=None, *args, **kwargs):
            resize_calls.append((size, resample))
            return orig_resize(img, size, resample, *args, **kwargs)

        def tracked_save(img, fp, format=None, *args, **kwargs):
            save_calls.append((format, dict(kwargs)))
            return orig_save(img, fp, format, *args, **kwargs)

        with patch.object(Image.Image, 'resize', tracked_resize), patch.object(
                Image.Image, 'save', tracked_save):
            capture._produce({
                'display_id': 'screen', 'handoff_id': 'h1', 'topology_version': 1,
                'request_id': 'r1', 'max_width': 1920, 'max_height': 1200, 'compact': False,
            }, lane, capture._generation)
            capture._produce({
                'display_id': 'screen', 'handoff_id': 'h1', 'topology_version': 1,
                'request_id': 'r2', 'max_width': 1440, 'max_height': 900, 'compact': True,
            }, lane, capture._generation)

        self.assertEqual(len(sent), 2)
        self.assertEqual(resize_calls[0], ((1920, 1080), Image.Resampling.LANCZOS))
        self.assertEqual(resize_calls[1], ((1440, 810), Image.Resampling.LANCZOS))
        self.assertEqual(save_calls[0], ('JPEG', {'quality': 92, 'subsampling': 0}))
        self.assertEqual(save_calls[1], ('JPEG', {'quality': 85, 'subsampling': 0}))
        decoded = Image.open(BytesIO(base64.b64decode(sent[0]['jpeg'])))
        self.assertEqual(JpegImagePlugin.get_sampling(decoded), 0)

    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('app.remote_video'))
        from app import remote_video
        return remote_video

    def test_letterbox_preserves_aspect_and_upscales(self):
        video = self.module()
        self.assertEqual(video.fit_rect((1920, 1080), (1000, 1000)), (420, 0, 1080, 1080))
        self.assertEqual(video.fit_rect((1920, 1080), (3840, 2160)), (0, 0, 1920, 1080))

    def test_capture_requires_active_matching_handoff_and_display(self):
        video = self.module()
        client = SimpleNamespace(is_active=True, active_topology_config={
            'destination_display_id': 'screen', 'handoff_id': 'handoff', 'topology_version': 2})
        request = dict(display_id='screen', handoff_id='handoff', topology_version=2,
                       request_id='request', max_width=1920, max_height=1080)
        self.assertTrue(video.capture_authorized(client, request))
        for key, value in [('display_id', 'other'), ('handoff_id', 'old'), ('max_width', 100000)]:
            self.assertFalse(video.capture_authorized(client, dict(request, **{key: value})))
        client.is_active = False
        self.assertFalse(video.capture_authorized(client, request))

    def test_decoder_rejects_mismatched_and_oversized_images(self):
        video = self.module()
        output = BytesIO()
        Image.new('RGB', (32, 24)).save(output, 'JPEG')
        frame = dict(width=32, height=24, jpeg=base64.b64encode(output.getvalue()).decode())
        self.assertEqual(video.decode_frame(frame).size, (32, 24))
        with self.assertRaises(ValueError):
            video.decode_frame(dict(frame, width=100000))
        with self.assertRaises(ValueError):
            video.decode_frame(dict(frame, width=64))
        with self.assertRaises(ValueError):
            video.decode_frame(dict(frame, jpeg='not base64'))
