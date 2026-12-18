"""Pull-based monitor video over the existing paired TLS lanes.

Only one frame may be outstanding. Capture, JPEG work and socket sends never
run on Tk's thread. Requests are bound to an acknowledged cursor handoff.
"""
import base64
import binascii
from app.hashing import new_hasher
from io import BytesIO
import logging
import secrets
import socket
import threading
import time
import uuid

from PIL import Image

from app.input_router import RemoteClient
from app.ports import DEFAULT_STREAM_PORT

logger = logging.getLogger(__name__)

# Replacement viewers must wait off-thread until the old receiver releases
# its UDP port. Tk remains free to process DXGI window messages during cleanup.
_receiver_cleanup_lock = threading.Lock()
_receiver_cleanup = {}
MAX_DIMENSION = 8192
MAX_PIXELS = 34_000_000
MAX_JPEG_BYTES = 12 * 1024 * 1024
FRAME_TIMEOUT = 3.5
JPEG_INITIAL_TIMEOUT = 4.5
STALL_TIMEOUT = 6.0
INITIAL_STALL_TIMEOUT = 8.0
FRAME_INTERVAL = 1 / 20
# Give the worker time to switch transports before the Tk watchdog returns
# control to the local display. Keep the original hard watchdog deadline.
KEYFRAME_RETRY_AFTER = 0.45
KEYFRAME_RETRY_INTERVAL = 0.55
STREAM_START_ACK_TIMEOUT = 3.0
NATIVE_FALLBACK_TIMEOUT = 4.0
FIRST_NATIVE_FRAME_TIMEOUT = 3.5
ABR_INTERVAL = 0.5
MIN_BITRATE_KBPS = 2500
INITIAL_BITRATE_CAP_KBPS = 8000
NATIVE_RETRY_DELAY = 8.0
NATIVE_RETRY_BACKOFF = 20.0
MAX_CONSECUTIVE_JPEG_TIMEOUTS = 3
JPEG_MAX_WIDTH = 1920
JPEG_MAX_HEIGHT = 1200
JPEG_COMPACT_MAX_WIDTH = 1440
JPEG_COMPACT_MAX_HEIGHT = 900


def fit_rect(viewport, source):
    width, height = viewport
    source_width, source_height = source
    if min(width, height, source_width, source_height) <= 0:
        raise ValueError('positive image dimensions required')
    scale = min(width / source_width, height / source_height)
    fitted_width = max(1, round(source_width * scale))
    fitted_height = max(1, round(source_height * scale))
    return ((width - fitted_width) // 2, (height - fitted_height) // 2,
            fitted_width, fitted_height)


def valid_size(width, height):
    return (type(width) is int and type(height) is int
            and 0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION
            and width * height <= MAX_PIXELS)


def capture_authorized(client, request):
    active = getattr(client, 'active_topology_config', None) or {}
    return bool(
        getattr(client, 'is_active', False)
        and isinstance(request.get('request_id'), str)
        and 0 < len(request['request_id']) <= 64
        and isinstance(request.get('handoff_id'), str) and request['handoff_id']
        and request.get('handoff_id') == active.get('handoff_id')
        and request.get('display_id') == active.get('destination_display_id')
        and type(request.get('topology_version')) is int
        and request['topology_version'] == active.get('topology_version')
        and valid_size(request.get('max_width'), request.get('max_height'))
    )


def decode_frame(frame):
    width, height = frame.get('width'), frame.get('height')
    encoded = frame.get('jpeg')
    if (not valid_size(width, height) or not isinstance(encoded, str)
            or len(encoded) > (MAX_JPEG_BYTES + 2) // 3 * 4):
        raise ValueError('invalid video frame bounds')
    try:
        payload = base64.b64decode(encoded, validate=True)
        if len(payload) > MAX_JPEG_BYTES:
            raise ValueError('video frame too large')
        with Image.open(BytesIO(payload)) as image:
            if image.format != 'JPEG' or image.size != (width, height):
                raise ValueError('video dimensions do not match')
            return image.convert('RGB')
    except (binascii.Error, OSError, Image.DecompressionBombError) as error:
        raise ValueError('invalid video image') from error


class ClientVideoCapture:
    def __init__(self, client, capture=None):
        self.client = client
        self.capture = capture
        self._lock = threading.Lock()
        self._busy = False
        self._pending = None
        self._generation = 0

    def cancel(self):
        with self._lock:
            self._generation += 1
            self._pending = None

    def request(self, request):
        client = self.client
        if not capture_authorized(client, request):
            return False
        lane = getattr(client, 'data_network', None)
        if lane is None or not lane.authenticated:
            return False
        with self._lock:
            job = (dict(request), lane, self._generation)
            if self._busy:
                # A new monitor may be acknowledged while the preceding
                # capture is still running. Keep only the newest request.
                self._pending = job
                return True
            self._busy = True
        threading.Thread(target=self._drain, args=(job,),
                         name='remote-capture', daemon=True).start()
        return True

    def _drain(self, job):
        while job is not None:
            self._produce(*job)
            with self._lock:
                job, self._pending = self._pending, None
                if job is None:
                    self._busy = False

    def _produce(self, request, lane, generation):
        try:
            if generation != self._generation or not capture_authorized(self.client, request):
                return
            # The rectangle comes from local Windows discovery, never the wire.
            group = self.client.display_group
            display = group.display(request['display_id'])
            rect = display.rect
            if not display.enabled or not valid_size(rect.right - rect.left, rect.bottom - rect.top):
                return
            capture = self.capture
            if capture is None:
                from app.windows_capture import capture_monitor
                image, cursor = capture_monitor(rect, draw_cursor=request.get('client_cursor', True) is True)
            else:
                image, cursor = capture(rect)
            _, _, width, height = fit_rect(
                (request['max_width'], request['max_height']), image.size)
            compact = request.get('compact') is True
            # Never upscale on the wire. Viewer upscales when appropriate.
            if width < image.width or height < image.height:
                image = image.resize((width, height), Image.Resampling.LANCZOS)
            # Only hash for peers that understand repeat frames. A repeat is
            # valid only against the last image this viewer already decoded.
            digest = None
            if 'previous_digest' in request:
                digest = new_hasher(image.tobytes()).hexdigest()
                if (request.get('previous_digest') == digest
                        and generation == self._generation and self.client.data_network is lane
                        and capture_authorized(self.client, request)):
                    lane.send_message({
                        'type': 'remote_video_frame', 'request_id': request['request_id'],
                        'handoff_id': request['handoff_id'], 'display_id': request['display_id'],
                        'repeat': digest,
                    })
                    return
            output = BytesIO()
            # Keep 4:4:4 chroma subsampling so desktop text remains crisp on fallback.
            image.save(output, 'JPEG', quality=85 if compact else 92, subsampling=0)
            payload = output.getvalue()
            if len(payload) > MAX_JPEG_BYTES:
                return
            if (generation != self._generation or self.client.data_network is not lane
                    or not capture_authorized(self.client, request)):
                return
            lane.send_message({
                'type': 'remote_video_frame', 'request_id': request['request_id'],
                'handoff_id': request['handoff_id'], 'display_id': request['display_id'],
                'width': image.width, 'height': image.height,
                'cursor': list(cursor), 'digest': digest,
                'client_cursor': request.get('client_cursor', True) is True,
                'jpeg': base64.b64encode(payload).decode('ascii'),
            })
        except Exception as error:
            logger.warning('Remote capture failed (%s)', type(error).__name__)


class ServerVideoReceiver:
    def __init__(self, server, viewport, viewport_hwnd=None, stream_port=None):
        self.server = server
        self.client_cursor = False
        self.show_client_cursor = False
        self.bitrate = 14000
        self.viewport = viewport
        self.viewport_hwnd = viewport_hwnd
        base_port = getattr(server.control_network, 'port', None)
        self.stream_port = stream_port or (base_port + 3 if type(base_port) is int and 0 < base_port <= 65532
                                           else DEFAULT_STREAM_PORT)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._expected = None
        self._incoming = None
        self._latest = None
        self.selection = None
        self.last_frame_at = 0.0
        self.started_at = 0.0
        self.failed_selection = None

        # Native streaming state
        self._native_receiver = None
        self._native_active = False
        self._native_stream_id = None
        self._native_cursor = False
        self._native_failed_selection = None
        self._fallback_sessions = {}
        self._native_recovery_attempts = {}
        self._active_bitrate_kbps = 0
        self._compatibility = False
        self._native_started_event = threading.Event()
        self._native_started_success = False
        self._pending_native_size = None
        self._cleanup_complete = threading.Event()
        with _receiver_cleanup_lock:
            self._previous_cleanup = _receiver_cleanup.get(self.stream_port)
            _receiver_cleanup[self.stream_port] = self._cleanup_complete

        server.data_network.register_callback('remote_video_frame', self.receive)
        server.control_network.register_callback('stream_started', self._on_stream_started)
        self._thread = threading.Thread(target=self._run, name='remote-video', daemon=True)
        self._thread.start()

    def _on_stream_started(self, message):
        if (self._native_stream_id is not None
                and message.get('stream_id') == self._native_stream_id):
            self._native_started_success = bool(message.get('success'))
            self._native_cursor = message.get('client_cursor') is True and self._native_started_success
            self._native_started_event.set()

    def is_native_active(self):
        return bool(getattr(self, '_native_active', False) and not self._stop.is_set())

    def native_picture_ready(self, selection):
        return self.selection == selection and self.is_native_active() and self.last_frame_at > 0

    def resize(self, width, height):
        self.viewport = (width, height)
        with self._lock:
            self._pending_native_size = (width, height)

    def _apply_native_resize(self):
        with self._lock:
            size = getattr(self, '_pending_native_size', None)
            self._pending_native_size = None
        receiver = getattr(self, '_native_receiver', None)
        if receiver is not None and size is not None:
            try:
                receiver.resize(*size)
            except Exception as error:
                logger.debug("Native receiver resize failed: %s", error)

    def _start_native(self, selection, recovering=False):
        from app.native_streamer import (
            is_native_streaming_supported,
            NativeStreamerReceiver,
            STREAMER_EVENT_FIRST_FRAME,
            STREAMER_EVENT_NEED_KEYFRAME,
            STREAMER_EVENT_ERROR,
        )
        if not self.viewport_hwnd or not is_native_streaming_supported():
            return False
        try:
            self._stop_native()
            self._native_stream_id = stream_id = uuid.uuid4().hex
            self._native_cursor = False
            self._native_started_event.clear()
            self._native_started_success = False

            # Option A: Direct 256-bit CSPRNG key delivered over TLS Control Lane
            stream_key = secrets.token_bytes(32)

            # Resolve server IP on the network interface used by this client
            server_ip = None
            if hasattr(self.server.control_network, 'connection'):
                conn = self.server.control_network.connection(selection.session_id)
                if conn and getattr(conn, 'sock', None):
                    try:
                        server_ip = conn.sock.getsockname()[0]
                    except Exception:
                        pass
            if not server_ip or server_ip in ('0.0.0.0', ''):
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.connect(('8.8.8.8', 80))
                    server_ip = s.getsockname()[0]
                    s.close()
                except Exception:
                    server_ip = '127.0.0.1'

            def on_native_event(code, msg):
                if stream_id != self._native_stream_id or self._stop.is_set():
                    return
                if code == STREAMER_EVENT_FIRST_FRAME:
                    logger.info("First H.264 frame presented")
                elif code == STREAMER_EVENT_NEED_KEYFRAME:
                    try:
                        self.server.control_network.send_message({
                            'type': 'stream_keyframe_request',
                            'session_id': selection.session_id,
                            'stream_id': self._native_stream_id,
                        }, session_id=selection.session_id)
                    except Exception:
                        pass
                elif code == STREAMER_EVENT_ERROR:
                    logger.warning("Native receiver error (%s), falling back to GDI/JPEG", msg)
                    self._native_failed_selection = selection
                    self._native_active = False

            paused_discovery = getattr(self.server, 'pause_lan_discovery', None)
            if callable(paused_discovery):
                paused_discovery()
            self._native_receiver = NativeStreamerReceiver(self.viewport_hwnd, on_event=on_native_event)
            started = self._native_receiver.start(self.stream_port, stream_key)
            if not started:
                self._stop_native()
                return False
            with self._lock:
                self._pending_native_size = self.viewport

            if recovering:
                attempts_map = self.__dict__.setdefault('_native_recovery_attempts', {})
                if len(attempts_map) >= 16 and selection.session_id not in attempts_map:
                    attempts_map.pop(next(iter(attempts_map)))
                attempts = attempts_map.get(selection.session_id, 0) + 1
                attempts_map[selection.session_id] = attempts
                target_bitrate = max(
                    MIN_BITRATE_KBPS,
                    min(self.bitrate - 1000, 6000 if attempts == 1 else 4000),
                )
            else:
                target_bitrate = min(self.bitrate, INITIAL_BITRATE_CAP_KBPS)
            self._active_bitrate_kbps = target_bitrate

            sent = self.server.control_network.send_message({
                'type': 'stream_start',
                'session_id': selection.session_id,
                'stream_id': self._native_stream_id,
                'server_ip': server_ip,
                'udp_port': self.stream_port,
                'display_id': selection.display_id,
                'stream_key': base64.b64encode(stream_key).decode('ascii'),
                'fps': 30 if recovering else 60,
                'bitrate_kbps': target_bitrate,
                'max_width': int(self.viewport[0]),
                'max_height': int(self.viewport[1]),
                'fec': True,
                'client_cursor': self.client_cursor,
            }, session_id=selection.session_id)
            if not sent:
                self._stop_native()
                return False

            # Wait up to 3.0s for client's stream_started acknowledgment (allows HW MFT init on Wi-Fi).
            if self._native_started_event.wait(STREAM_START_ACK_TIMEOUT) and self._native_started_success:
                if self._native_failed_selection == selection:
                    self._stop_native()
                    return False
                self._native_active = True
                logger.info("Video sender acknowledged startup, awaiting first H.264 frame")
                return True
            else:
                logger.info("Client did not start native stream, falling back to GDI/JPEG")
                self._stop_native()
                return False
        except Exception as exc:
            logger.warning("Failed to start native receiver (%s), falling back to GDI/JPEG", exc)
            self._stop_native()
            return False

    def _stop_native(self, session_id=None):
        if self._native_stream_id is not None:
            sid = session_id or (self.selection.session_id if self.selection else None)
            if sid:
                try:
                    self.server.control_network.send_message({
                        'type': 'stream_stop',
                        'session_id': sid,
                        'stream_id': self._native_stream_id,
                    }, session_id=sid)
                except Exception:
                    pass
            self._native_stream_id = None
        self._native_active = False
        self.show_client_cursor = False
        if self._native_receiver is not None:
            try:
                self._native_receiver.stop()
                self._native_receiver.destroy()
            except Exception:
                pass
            self._native_receiver = None
        resume_discovery = getattr(self.server, 'resume_lan_discovery', None)
        if callable(resume_discovery):
            resume_discovery()

    def stop(self):
        self._stop.set()
        self._wake.set()
        data_net = getattr(self.server, 'data_network', None)
        unregister_data = getattr(data_net, 'unregister_callback', None)
        if callable(unregister_data):
            unregister_data('remote_video_frame', self.receive)
        control_net = getattr(self.server, 'control_network', None)
        unregister_control = getattr(control_net, 'unregister_callback', None)
        if callable(unregister_control):
            unregister_control('stream_started', self._on_stream_started)
        # Tk must keep pumping window messages while DXGI Present completes.
        # Only the video worker may resize, stop, or destroy the renderer.
        with self._lock:
            self._expected = self._incoming = self._latest = None

    def current_selection(self):
        router = getattr(self.server, 'input_router', None)
        if router is None or getattr(self.server, 'routing_suspended', False):
            return None
        state = router.state
        return state if isinstance(state, RemoteClient) else None

    def receive(self, frame):
        with self._lock:
            expected = self._expected
            if expected is None or self._stop.is_set():
                return False
            request_id, selection, _sent_at = expected
            if (frame.get('session_id') != selection.session_id
                    or frame.get('peer_identity') != selection.machine_id
                    or frame.get('request_id') != request_id
                    or frame.get('handoff_id') != selection.handoff_id
                    or frame.get('display_id') != selection.display_id
                    or self.current_selection() != selection):
                return False
            # Network callback stores at most one response; decoding is off-lane.
            self._incoming = frame
            self._wake.set()
            return True

    def take_frame(self):
        with self._lock:
            result, self._latest = self._latest, None
            return result

    def stalled(self, now=None):
        now = time.monotonic() if now is None else now
        selection = self.current_selection()
        if selection is None or selection != self.selection:
            return False
        elapsed = now - self.last_frame_at if self.last_frame_at > 0.0 else now - self.started_at
        timeout = STALL_TIMEOUT if self.last_frame_at > 0.0 else INITIAL_STALL_TIMEOUT
        if selection == self.failed_selection:
            return True
        return elapsed >= timeout

    def _run(self):
        try:
            previous = getattr(self, '_previous_cleanup', None)
            if previous is not None:
                previous.wait()
            self._run_loop()
        finally:
            try:
                self._stop_native()
            finally:
                complete = getattr(self, '_cleanup_complete', None)
                if complete is not None:
                    complete.set()
                    with _receiver_cleanup_lock:
                        if _receiver_cleanup.get(self.stream_port) is complete:
                            del _receiver_cleanup[self.stream_port]

    def _run_loop(self):
        from app.preferences import UserPreferences
        previous_digest = None
        previous_size = None
        last_full = 0.0
        compact = False
        retry_blocked = False
        consecutive_timeouts = 0
        fast_frames = 0
        while not self._stop.is_set():
            selection = self.current_selection()
            if selection != self.selection:
                if self.selection is not None:
                    self._stop_native(self.selection.session_id)
                previous_digest = None
                retry_blocked = False
                consecutive_timeouts = 0
                fast_frames = 0
                compact = selection is not None and selection.session_id in self._fallback_sessions
                self.show_client_cursor = False
                if selection is not None:
                    prefs = UserPreferences()
                    self.client_cursor, self.bitrate = prefs.video_options()
                    self._compatibility = prefs.video_compatibility()
                self.selection = selection
                self.started_at = time.monotonic()
                self.last_frame_at = 0.0
                with self._lock:
                    self._latest = self._incoming = self._expected = None

            if selection is None or selection == self.failed_selection:
                self._stop_native()
                self._stop.wait(0.02)
                continue

            # Keep the last JPEG on the canvas until a new native frame is presented.
            # A silent UDP path gets another chance only on a later crossing.
            retry_at = self._fallback_sessions.get(selection.session_id)
            recovering = retry_at is not None
            if (self.viewport_hwnd is not None
                    and not self._compatibility
                    and not retry_blocked
                    and self._native_failed_selection != selection
                    and (not recovering or time.monotonic() >= retry_at)
                    and not self._native_active):
                self._native_failed_selection = None
                if recovering:
                    logger.info("Retrying H.264 at 30 fps")
                    self.last_frame_at = 0.0
                    self.started_at = time.monotonic()
                    previous_digest = None
                if self._start_native(selection, recovering=recovering):
                    self.started_at = time.monotonic()
                else:
                    self._native_failed_selection = selection
                    if self.current_selection() != selection or self._stop.is_set():
                        continue

            # While native streaming is active, monitor its liveness and adapt bitrate live.
            last_native_count = 0
            if self._native_active:
                last_kf_request_at = 0.0
                last_abr_at = time.monotonic()
                prev_metrics = (0, 0, 0, 0)
                clean_intervals = 0
                current_bitrate = self._active_bitrate_kbps or min(self.bitrate, INITIAL_BITRATE_CAP_KBPS)

                while (not self._stop.is_set()
                       and self.current_selection() == selection
                       and self._native_active):
                    self._apply_native_resize()
                    receiver = getattr(self, '_native_receiver', None)
                    if receiver is not None:
                        current_count = receiver.get_frame_count()
                        if current_count > last_native_count:
                            # Query on the receiver worker, never during Tk teardown.
                            embedded = receiver.get_cursor_in_frame()
                            self.show_client_cursor = self._native_cursor or embedded is True
                            last_kf_request_at = 0.0
                            last_native_count = current_count
                            self.last_frame_at = time.monotonic()
                            if recovering and self.last_frame_at - self.started_at >= 10:
                                self._fallback_sessions.pop(selection.session_id, None)
                                self.__dict__.get('_native_recovery_attempts', {}).pop(selection.session_id, None)
                                recovering = False
                                logger.info("H.264 stable for 10 seconds after recovery")

                    now = time.monotonic()
                    # Closed-loop live ABR (no stream restart): react to gaps/evictions/FEC recoveries.
                    if receiver is not None and hasattr(receiver, 'get_metrics') and now - last_abr_at >= ABR_INTERVAL:
                        metrics = receiver.get_metrics()
                        if isinstance(metrics, tuple) and len(metrics) == 4:
                            d_pres = metrics[0] - prev_metrics[0]
                            d_gaps = metrics[1] - prev_metrics[1]
                            d_fec = metrics[2] - prev_metrics[2]
                            d_evict = metrics[3] - prev_metrics[3]
                            prev_metrics = metrics
                            target = current_bitrate
                            if d_gaps > 0 or d_evict > 0:
                                clean_intervals = 0
                                target = max(MIN_BITRATE_KBPS, int(current_bitrate * 0.8))
                            elif d_fec >= 3:
                                clean_intervals = 0
                            elif d_pres > 0:
                                clean_intervals += 1
                                if clean_intervals >= 2 and current_bitrate < self.bitrate:
                                    clean_intervals = 0
                                    target = min(self.bitrate, current_bitrate + 1000)
                            if abs(target - current_bitrate) >= 500:
                                current_bitrate = target
                                self._active_bitrate_kbps = target
                                try:
                                    self.server.control_network.send_message({
                                        'type': 'stream_bitrate',
                                        'session_id': selection.session_id,
                                        'stream_id': self._native_stream_id,
                                        'bitrate_kbps': int(target),
                                    }, session_id=selection.session_id)
                                except OSError:
                                    pass
                        last_abr_at = now
                    elapsed = (now - self.last_frame_at
                               if self.last_frame_at > 0.0
                               else now - self.started_at)
                    timeout = NATIVE_FALLBACK_TIMEOUT if last_native_count else FIRST_NATIVE_FRAME_TIMEOUT
                    if elapsed >= KEYFRAME_RETRY_AFTER and (
                        last_kf_request_at == 0.0 or now - last_kf_request_at >= KEYFRAME_RETRY_INTERVAL
                    ):
                        last_kf_request_at = now
                        try:
                            self.server.control_network.send_message({
                                'type': 'stream_keyframe_request',
                                'session_id': selection.session_id,
                                'stream_id': self._native_stream_id,
                            }, session_id=selection.session_id)
                        except OSError:
                            logger.warning('Video keyframe request failed')
                    if elapsed >= timeout:
                        stats = ''
                        if receiver is not None and hasattr(receiver, 'get_stats'):
                            try:
                                stats = str(receiver.get_stats() or '').replace('\n', ' | ')
                            except Exception:
                                stats = ''
                        logger.warning(
                            "H.264 stalled after %d presented frames. Switching to paired JPEG video. %s",
                            last_native_count,
                            stats,
                        )
                        self._native_failed_selection = selection
                        break
                    self._stop.wait(0.02)
                if self._stop.is_set() or self.current_selection() != selection:
                    continue

            if self._native_failed_selection == selection:
                self._native_failed_selection = None
                if len(self._fallback_sessions) >= 16 and selection.session_id not in self._fallback_sessions:
                    self._fallback_sessions.pop(next(iter(self._fallback_sessions)))
                retry_blocked = recovering or not last_native_count
                delay = NATIVE_RETRY_BACKOFF if retry_blocked else NATIVE_RETRY_DELAY
                self._fallback_sessions[selection.session_id] = time.monotonic() + delay
                compact = True
                fast_frames = 0
            # An asynchronous decoder error can also leave the sender alive.
            # Stop it before requesting JPEGs so the two paths never compete.
            if self._native_receiver is not None:
                self.started_at = time.monotonic()
                self.last_frame_at = 0.0
                self._stop_native()
                compact = True
                fast_frames = 0

            # Fallback path: pull-based GDI/JPEG frame loop
            if previous_size != (self.viewport, compact):
                previous_digest = None
                previous_size = (self.viewport, compact)
            # Repaint even a completely static display after a surface change.
            if time.monotonic() - last_full >= 1:
                previous_digest = None
            request_id = uuid.uuid4().hex
            started = time.monotonic()
            req_timeout = FRAME_TIMEOUT if self.last_frame_at > 0.0 else JPEG_INITIAL_TIMEOUT
            with self._lock:
                self._expected = (request_id, selection, started)
                self._incoming = None
                self._wake.clear()
            try:
                sent = self.server.control_network.send_message({
                    'type': 'remote_video_request', 'request_id': request_id,
                    'display_id': selection.display_id, 'handoff_id': selection.handoff_id,
                    'topology_version': self.server.input_router.topology.version,
                    'previous_digest': previous_digest, 'client_cursor': self.client_cursor,
                    'compact': compact,
                    'max_width': min(self.viewport[0], JPEG_COMPACT_MAX_WIDTH if compact else JPEG_MAX_WIDTH),
                    'max_height': min(self.viewport[1], JPEG_COMPACT_MAX_HEIGHT if compact else JPEG_MAX_HEIGHT),
                }, session_id=selection.session_id)
                if not sent:
                    raise ValueError('video request failed')
                # Wake frequently on ownership changes without waiting a full second.
                while (not self._stop.is_set() and self.current_selection() == selection
                       and time.monotonic() - started < req_timeout):
                    if self._wake.wait(0.02):
                        break
                with self._lock:
                    frame = self._incoming
                    self._expected = self._incoming = None
                if self._stop.is_set() or self.current_selection() != selection:
                    continue
                if frame is None or time.monotonic() - started >= req_timeout:
                    consecutive_timeouts += 1
                    fast_frames = 0
                    if consecutive_timeouts < MAX_CONSECUTIVE_JPEG_TIMEOUTS:
                        logger.warning(
                            'JPEG frame timed out (%d/%d); retrying',
                            consecutive_timeouts,
                            MAX_CONSECUTIVE_JPEG_TIMEOUTS,
                        )
                        compact = True
                        previous_digest = None
                        continue
                    raise ValueError('video frame timed out')
                consecutive_timeouts = 0
                if previous_digest and frame.get('repeat') == previous_digest:
                    self.last_frame_at = time.monotonic()
                    self._stop.wait(max(0, FRAME_INTERVAL - (time.monotonic() - started)))
                    continue
                image = decode_frame(frame)
                last_full = time.monotonic()
                elapsed = last_full - started
                if not compact and elapsed > 0.45:
                    logger.info('Slow JPEG response. Reducing fallback frame size')
                    compact = True
                    fast_frames = 0
                elif compact and elapsed < 0.25:
                    fast_frames += 1
                    if fast_frames >= 5:
                        compact = False
                        fast_frames = 0
                else:
                    fast_frames = 0
                if not self.last_frame_at:
                    logger.info("First paired JPEG frame decoded in %.0f ms", elapsed * 1000)
                digest = frame.get('digest')
                previous_digest = digest if isinstance(digest, str) and len(digest) == 64 else None
                # Legacy GDI senders always composite the remote pointer.
                self.show_client_cursor = frame.get('client_cursor', True) is True
                x, y, width, height = fit_rect(self.viewport, image.size)
                if image.size != (width, height):
                    image = image.resize((width, height), Image.Resampling.LANCZOS)
                if self.current_selection() == selection and not self._stop.is_set():
                    with self._lock:
                        self._latest = (selection, image, (x, y), frame.get('cursor'))
                        self.last_frame_at = time.monotonic()
            except Exception as error:
                logger.warning('Paired JPEG video failed (%s, response received=%s); will retry',
                               type(error).__name__, self._wake.is_set())
                consecutive_timeouts = 0
                compact = True
                previous_digest = None
                self._stop.wait(0.5)
                continue
            self._stop.wait(max(0, FRAME_INTERVAL - (time.monotonic() - started)))

