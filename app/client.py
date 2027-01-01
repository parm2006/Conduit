import base64
import hmac
import ipaddress
import logging
import threading
import os
import socket
from pathlib import Path
from app.network import NetworkClient
from app.trust import PeerTrustStore
from app.crypto import load_identity
from app.machine_network import is_lan_ipv4, local_mac_for_ip, normalize_mac
from app.role_swap import (
    ROLE_SWAP_REASONS,
    normalize_fingerprint,
    validate_role_swap_prepare,
)
from app.file_transfer.transport import FileLaneClient
from app.file_transfer.paste_coordinator import ClipboardOfferState, PasteCoordinator
from app.file_transfer.hotkey import WindowsPasteHotkeyMonitor
from app.file_transfer.paste_service import FilePasteService
from app.file_transfer.publisher import VirtualPastePublisher
from app.file_transfer.receiver import TransferReceiver
from app.file_transfer.selection import snapshot_selection
from app.file_transfer.sender import TransferSender
from app.file_transfer.controller import TransferController
from app.file_transfer.cancellation import TransferCancellation
from app.input_handler import InputHandler, TopologyEdgeRegion
from app.clipboard_handler import ClipboardHandler
from app.clipboard_formats import encode_clipboard_message
from app.latest_wins_sender import LatestWinsSender
from app.input_geometry import client_entry_position
from app.display_topology import NativeRect, edge_entry_point
from app.safe_errors import error_name, public_error_message
from app.global_hotkey import GlobalHotkeyMonitor
from app.machine_identity import windows_machine_id
from app.ports import DEFAULT_FILE_PORT
from app.browser_handoff.desktop import BrowserHandoffDesktop
from app.browser_handoff.endpoint import BrowserHandoffEndpoint
from app.browser_handoff.coordinator import BrowserHandoffCoordinator
from app.browser_handoff.windows_drag import WinEventMoveObserver
from app.windows_displays import (
    DisplayChangeMonitor,
    WindowsDisplayDiscovery,
    display_group_to_message,
)

logger = logging.getLogger(__name__)


def _message_rect(values):
    if not isinstance(values, list) or len(values) != 4:
        return None
    if any(type(value) is not int for value in values):
        return None
    left, top, right, bottom = values
    if right <= left or bottom <= top:
        return None
    return NativeRect(left, top, right, bottom)


from app.browser_handoff.bounds import browser_bounds_to_physical as _browser_bounds_to_physical
from app.browser_handoff.launcher import BrowserWakeController

class ConduitClient:
    def __init__(
        self, password=None, on_transfer_status=None, fingerprint_approval=None,
        trust_store=None, lane_timeout=15.0, on_app_shutdown=None,
        expected_mac=None, preapproved_fingerprint=None,
        configured_network=None, configured_network_server_id=None,
        signing_key_loader=None, configured_network_store=None,
        on_configured_network_enrolled=None, on_configured_network_rejected=None,
    ):
        self.password = "" if password is None else password
        self.configured_network = configured_network
        self.configured_network_server_id = configured_network_server_id
        self.signing_key_loader = signing_key_loader
        self.configured_network_store = configured_network_store
        self.on_configured_network_enrolled = on_configured_network_enrolled
        self.on_configured_network_rejected = on_configured_network_rejected
        self._pending_cn_enrollment = None
        self._cn_enroll_lock = threading.Lock()
        self.trust_store = trust_store or PeerTrustStore()
        self.fingerprint_approval = fingerprint_approval
        self.lane_timeout = float(lane_timeout)
        self.on_app_shutdown = on_app_shutdown
        self.windows_name = socket.gethostname()
        self.machine_id = windows_machine_id()
        self.browser_wake_controller = BrowserWakeController()
        self.browser_handoff_desktop = BrowserHandoffDesktop(start_bridge=False)
        self.browser_handoff_endpoint = BrowserHandoffEndpoint(
            machine_id=self.machine_id,
            desktop=self.browser_handoff_desktop,
            send_control=lambda message: self.control_network.send_message(message),
            wake_browser=lambda: self.browser_wake_controller.wake(activate=True),
        )
        self.browser_move_observer = WinEventMoveObserver()
        self.browser_handoff_coordinator = BrowserHandoffCoordinator(
            desktop=self.browser_handoff_desktop,
            move_tracker=self.browser_move_observer.tracker,
            move_diagnostics=self.browser_move_observer.diagnostic_snapshot,
            to_physical=_browser_bounds_to_physical,
            send_candidate=self._send_browser_candidate,
        )
        self.display_discovery = WindowsDisplayDiscovery()
        self.display_group = None
        self.display_monitor = DisplayChangeMonitor(
            self.display_discovery,
            self.machine_id,
            self.windows_name,
            self._on_display_group_changed,
        )
        self.pending_topology = None
        self.active_topology_config = None
        self.committed_topology = None
        self.control_network = NetworkClient(
            self.password, role='control', trust_store=self.trust_store,
            fingerprint_approval=fingerprint_approval,
            expected_mac=expected_mac,
            preapproved_fingerprint=preapproved_fingerprint,
            configured_network=configured_network,
            configured_network_server_id=configured_network_server_id,
            signing_key_loader=self._load_configured_signing_key,
            peer_identity=self.machine_id,
            windows_name=self.windows_name,
        )
        self.data_network = None
        self.file_network = FileLaneClient(peer_identity=self.machine_id)
        self.transfer_controller = TransferController()
        if on_transfer_status:
            self.transfer_controller.subscribe(on_transfer_status)
        self.file_receiver = TransferReceiver(Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Conduit' / 'transfers' / 'client', controller=self.transfer_controller)
        self.file_receiver.attach(self.file_network)
        self.transfer_cancellation = TransferCancellation(
            self.file_network, self.transfer_controller, self.file_receiver
        )
        self.file_network.register_callback(
            'disconnected', lambda metadata, payload: self.on_disconnected(metadata)
        )
        self.file_publisher = VirtualPastePublisher(
            on_clipboard_change_begin=(
                lambda: self.clipboard.begin_internal_change()
            ),
            on_clipboard_change_end=(
                lambda suppress: self.clipboard.end_internal_change(suppress)
            ),
        )
        self.input_handler = InputHandler()
        self._paste_route_lock = threading.RLock()
        self.global_hotkey_monitor = GlobalHotkeyMonitor(
            on_emergency_exit=self._request_app_shutdown,
            on_reload_connection=self.request_cluster_reload,
        )
        self.is_active = False
        from app.remote_video import ClientVideoCapture
        self.video_capture = ClientVideoCapture(self)
        self.control_network.register_callback('remote_video_request', self.video_capture.request)
        self._native_sender = None
        self._native_stream_id = None
        self.control_network.register_callback('stream_start', self.on_stream_start)
        self.control_network.register_callback('stream_stop', self.on_stream_stop)
        self.control_network.register_callback('stream_keyframe_request', self.on_stream_keyframe_request)
        self.control_network.register_callback('stream_bitrate', self.on_stream_bitrate)
        self.clipboard_offer_state = ClipboardOfferState("client")
        self.control_connected = False
        self.data_connected = False
        self._disconnecting = False
        self.role_swap_available = False
        self.on_role_swap_availability_changed = None
        self.on_role_swap_prepare = None
        self.on_role_swap_commit = None
        self.on_role_swap_aborted = None
        self.on_role_swap_rejected = None
        self._pending_role_swap = None
        self._role_swap_lock = threading.Lock()
        
        # Setup control network callbacks
        self.control_network.register_callback('layout_config', self.on_layout_config)
        self.control_network.register_callback('topology_apply', self.on_topology_apply)
        self.control_network.register_callback('topology_commit', self.on_topology_commit)
        self.control_network.register_callback('topology_rollback', self.on_topology_rollback)
        self.control_network.register_callback('topology_finalize', self.on_topology_finalize)
        self.control_network.register_callback('topology_suspend', self.on_topology_suspend)
        self.control_network.register_callback(
            'display_inventory_request',
            lambda data: self.send_display_inventory(),
        )
        self.control_network.register_callback('switch', self.on_switch)
        self.control_network.register_callback('mouse_move', self.on_mouse_move)
        self.control_network.register_callback(
            'mouse_move_batch', self.on_mouse_move_batch
        )
        self.control_network.register_callback('mouse_position', self.on_mouse_position)
        self.control_network.register_callback('mouse_click', self.on_mouse_click)
        self.control_network.register_callback('mouse_scroll', self.on_mouse_scroll)
        self.control_network.register_callback('key_press', self.on_key_press)
        self.control_network.register_callback('key_release', self.on_key_release)
        self.control_network.register_callback('disconnected', self.on_disconnected)
        self.control_network.register_callback('file_lane_offer', self.on_file_lane_offer)
        self.control_network.register_callback(
            'clipboard_offer', self.on_remote_clipboard_offer
        )
        self.control_network.register_callback('file_manifest_request', self.on_file_manifest_request)
        self.control_network.register_callback('file_manifest_response', self.on_file_manifest_response)
        self.control_network.register_callback('file_manifest_failed', self.on_file_manifest_failed)
        self.control_network.register_callback('file_manifest_ack', self.on_file_manifest_ack)
        self.control_network.register_callback(
            'file_paste_intent', self.on_file_paste_intent
        )
        self.control_network.register_callback('reload_connection', lambda data: self.reload_connection())
        self.control_network.register_callback(
            'browser_handoff_request', self.browser_handoff_endpoint.on_control_message,
        )
        self.control_network.register_callback(
            'browser_handoff_result', self.browser_handoff_endpoint.on_control_message,
        )
        self.control_network.register_callback(
            'browser_handoff_wake', self.browser_handoff_endpoint.on_control_message,
        )
        self.control_network.register_callback(
            'role_swap_availability', self.on_role_swap_availability,
        )
        self.control_network.register_callback(
            'role_swap_prepare', self.on_role_swap_prepare_message,
        )
        self.control_network.register_callback(
            'role_swap_commit', self.on_role_swap_commit_message,
        )
        self.control_network.register_callback(
            'role_swap_abort', self.on_role_swap_abort_message,
        )
        self.control_network.register_callback(
            'role_swap_rejected', self.on_role_swap_rejected_message,
        )
        self.control_network.register_callback(
            'configured_network_enroll_prepare', self.on_configured_network_enroll_prepare,
        )
        self.control_network.register_callback(
            'configured_network_enroll_commit', self.on_configured_network_enroll_commit,
        )
        self.control_network.register_callback(
            'configured_network_rejected', self.on_configured_network_rejected_message,
        )
        self.control_network.register_callback(
            'configured_network_topology_sync', self.on_configured_network_topology_sync,
        )
        
        # Setup data network callbacks
        # Setup input callbacks
        self.input_handler.register_callback('client_edge_hit', self.on_client_edge_hit)
        self.input_handler.register_callback('client_browser_edge_hit', self.on_client_browser_edge_hit)

        # Setup clipboard
        self.clipboard = ClipboardHandler(
            on_clipboard_change=self.on_local_copy,
            on_clipboard_offer=self.on_local_clipboard_offer,
        )
        self.paste_coordinator = PasteCoordinator(self._request_remote_file_paste)
        self.hotkey_monitor = WindowsPasteHotkeyMonitor(self.paste_coordinator)
        self.file_paste_service = FilePasteService(
            self.control_network, self.file_receiver, self.file_publisher,
            TransferSender(self.file_network, controller=self.transfer_controller),
            lambda hash_algorithm: snapshot_selection(self.clipboard.read_file_selection(),
                                                       hash_algorithm=hash_algorithm),
        )
        self.clipboard_sender = LatestWinsSender(self._send_clipboard_snapshot)
        self.speed_scale_x = 1.0
        self.speed_scale_y = 1.0

    def cancel_transfer(self, job_id):
        return self.transfer_cancellation.request(job_id)

    def _request_app_shutdown(self):
        self.prepare_app_shutdown()
        callback = getattr(self, "on_app_shutdown", None)
        if callback is not None:
            callback()
            return
        self.disconnect()

    def prepare_app_shutdown(self):
        self._release_all_injected_input()

    def _release_all_injected_input(self):
        input_handler = getattr(self, "input_handler", None)
        if input_handler is None:
            return True
        release = (
            getattr(input_handler, 'release_all_injected_input', None)
            or input_handler.release_all_injected_keys
        )
        return release()

    def _get_paste_route_lock(self):
        lock = getattr(self, "_paste_route_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._paste_route_lock = lock
        return lock

    def on_disconnected(self, data):
        cancellation = getattr(self, 'transfer_cancellation', None)
        if cancellation is not None:
            cancellation.disconnect()
        logger.info("Disconnected from Server.")
        monitor = getattr(self, "display_monitor", None)
        if monitor is not None:
            monitor.stop()
        self.pending_topology = None
        self.committed_topology = None
        report_setup_failure = False
        internal_disconnect = False
        if hasattr(self, '_connect_lock'):
            with self._connect_lock:
                internal_disconnect = self._disconnecting
                self.control_connected = False
                self.data_connected = False
                self.file_connected = False
                if not internal_disconnect and not self._connect_callback_done:
                    self.connect_error = "secure session disconnected during setup"
                    report_setup_failure = True
        self.is_active = False
        self._clear_role_swap_state()
        self._stop_native_sender()
        self.clipboard.stop()
        self.clipboard_sender.stop()
        self.paste_coordinator.reset()
        self.hotkey_monitor.stop()
        self.global_hotkey_monitor.stop()
        if internal_disconnect:
            return
        if report_setup_failure:
            error = ConnectionError(self.connect_error)
            self.disconnect(preserve_failure=True, error=error)
            self._report_connect(
                False,
                "Connection was interrupted before setup finished. "
                "Check the network and try again.",
            )
        else:
            self.disconnect()

    def reload_connection(self):
        logger.info("RELOAD CONNECTION TRIGGERED on Client (Ctrl+Shift+Alt+R)! Soft-resetting and auto-reconnecting...")
        if hasattr(self, 'input_handler') and self.input_handler:
            try:
                self._release_all_injected_input()
            except Exception:
                pass
        
        on_reload = getattr(self, 'on_reload_callback', None)
        if on_reload is not None:
            logger.info("Invoking client on_reload_callback...")
            on_reload()
            return

        host = getattr(self, 'host', None)
        port = getattr(self, 'port', None)
        callback = getattr(self, '_connect_callback', None)
        password = getattr(self, 'password', '')
        
        self.disconnect()
        
        if host and port and callback:
            def _auto_reconnect():
                import time
                time.sleep(0.5)
                logger.info("Auto-reconnecting client to %s:%d...", host, port)
                new_client = ConduitClient(password=password)
                new_client.connect(host, port, callback)
            threading.Thread(target=_auto_reconnect, daemon=True).start()

    def request_cluster_reload(self):
        self._release_all_injected_input()
        network = getattr(self, "control_network", None)
        if network is not None and network.send_message({
            "type": "reload_connection_request",
        }):
            return True
        self.reload_connection()
        return False

    def set_screen_size(self, w, h):
        self.input_handler.set_screen_size(w, h)

    def connect(self, host, port, callback):
        browser_handoff = getattr(self, "browser_handoff_desktop", None)
        if browser_handoff is not None:
            browser_handoff.start()
        try:
            self.browser_move_observer.start()
        except Exception as error:
            logger.warning("Browser move observer unavailable (%s)", type(error).__name__)
        self.host = host
        self.port = port
        self.control_connected = False
        self.data_connected = False
        self.connect_error = None
        self.file_connected = False
        self._connect_callback = callback
        self._connect_callback_done = False
        self._connect_lock = threading.RLock()
        self._connect_deadline = None
        self._ready_started = False
        
        def _check_both_connected():
            self._maybe_finish_connect()

        def _control_callback(success, err):
            if success:
                logger.info("[1/3] Control lane (port %d): CONNECTED", port)
                self.control_connected = True
                self._connect_deadline = threading.Timer(
                    self.lane_timeout, self._on_lane_binding_timeout
                )
                self._connect_deadline.daemon = True
                self._connect_deadline.start()
                session = self.control_network.session_info
                self.data_network = NetworkClient(
                    self.password,
                    role='data',
                    trust_store=self.trust_store,
                    expected_fingerprint=self.control_network.peer_certificate_fingerprint(),
                    lane_token=session['data_token'],
                    session_id=session['session_id'],
                    peer_identity=self.machine_id,
                    windows_name=self.windows_name,
                )
                self.data_network.register_callback('clipboard_sync', self.on_remote_copy)
                self.data_network.register_callback('disconnected', self.on_disconnected)
                logger.info("[2/3] Connecting data lane (port %d)...", port + 1)
                self.data_network.connect(host, port + 1, _data_callback)
            else:
                logger.error("[1/3] Control lane (port %d) FAILED: %s", port, err)
                self.connect_error = err
                self.disconnect(
                    preserve_failure=True,
                    error=self.control_network.last_error or ConnectionError(err),
                )
                self._report_connect(False, err)

        def _data_callback(success, err):
            if success:
                logger.info("[2/3] Data lane (port %d): CONNECTED", port + 1)
                self.data_connected = True
                _check_both_connected()
            else:
                logger.error("[2/3] Data lane (port %d) FAILED: %s", port + 1, err)
                self.connect_error = err
                self.disconnect(
                    preserve_failure=True,
                    error=self.data_network.last_error or ConnectionError(err),
                )
                self._report_connect(False, err)

        logger.info("[1/3] Connecting control lane to %s:%d...", host, port)
        self.control_network.connect(host, port, _control_callback)

    def _report_connect(self, success, error):
        with self._connect_lock:
            if self._connect_callback_done:
                return
            self._connect_callback_done = True
            callback = self._connect_callback
            deadline, self._connect_deadline = self._connect_deadline, None
        if deadline is not None:
            deadline.cancel()
        if callback:
            callback(success, error)

    def _maybe_finish_connect(self):
        with self._connect_lock:
            if (
                self.connect_error or self._connect_callback_done
                or self._ready_started
                or not (
                    self.control_connected and self.data_connected
                    and self.file_connected
                )
                or not self.control_network.connected
                or self.data_network is None
                or not self.data_network.connected
                or self.file_network.sock is None
            ):
                logger.debug(
                    "Connection check incomplete: control=%s, data=%s, file=%s",
                    self.control_connected, self.data_connected, self.file_connected
                )
                return False
            self._ready_started = True
            try:
                self.control_network.commit_peer_trust()
                browser_handoff_endpoint = getattr(self, "browser_handoff_endpoint", None)
                if browser_handoff_endpoint is not None:
                    browser_handoff_endpoint.announce_all()
                if not self._all_lanes_live():
                    raise ConnectionError(
                        "secure session disconnected while becoming ready"
                    )
                self.clipboard.start()
                self.hotkey_monitor.start()
                self.global_hotkey_monitor.start()
                if self.send_display_inventory():
                    self.display_monitor.start(self.display_group)
                if not self._all_lanes_live():
                    self.clipboard.stop()
                    self.hotkey_monitor.stop()
                    self.global_hotkey_monitor.stop()
                    raise ConnectionError(
                        "secure session disconnected while starting services"
                    )
                logger.info("[ALL LANES BOUND] Control, Data, and File lanes successfully established!")
                self._report_connect(True, None)
                return True
            except Exception as error:
                logger.error("Session finish failed (%s)", error_name(error))
                message = public_error_message(error, "secure session setup failed")
                self.connect_error = message
                self.clipboard.stop()
                self.hotkey_monitor.stop()
                self.disconnect(preserve_failure=True, error=error)
                self._report_connect(False, message)
                return False

    def send_display_inventory(self, group=None, reason=None):
        try:
            discovery = getattr(self, "display_discovery", None)
            if discovery is None:
                discovery = WindowsDisplayDiscovery()
                self.display_discovery = discovery
            machine_id = getattr(self, "machine_id", socket.gethostname())
            windows_name = getattr(self, "windows_name", socket.gethostname())
            self.display_group = group or discovery.discover(
                machine_id,
                windows_name,
            )
            monitor = getattr(self, "display_monitor", None)
            if monitor is not None:
                monitor.update_baseline(self.display_group)
            message = {
                "type": "display_inventory",
                "inventory": display_group_to_message(self.display_group),
            }
            if reason is not None:
                message["reason"] = reason
            return self.control_network.send_message(message)
        except Exception as error:
            logger.error(
                "Could not send display inventory (%s)",
                error_name(error),
            )
            return False

    def _on_display_group_changed(self, group):
        return self.send_display_inventory(group, reason="display_changed")

    def _all_lanes_live(self):
        return (
            self.control_connected and self.data_connected
            and self.file_connected and self.control_network.connected
            and self.data_network is not None
            and self.data_network.connected
            and self.file_network.sock is not None
        )

    def _on_lane_binding_timeout(self):
        timeout_val = getattr(self, 'lane_timeout', 10.0)
        control_net = getattr(self, 'control_network', None)
        data_net = getattr(self, 'data_network', None)
        file_net = getattr(self, 'file_network', None)
        logger.error(
            "Connection deadline expired after %.1fs. Lane status: control=%s (connected=%s), data=%s (connected=%s), file=%s (sock=%s). Check port %s:%s firewall.",
            timeout_val,
            getattr(self, 'control_connected', False), getattr(control_net, 'connected', False) if control_net else False,
            getattr(self, 'data_connected', False), getattr(data_net, 'connected', False) if data_net else False,
            getattr(self, 'file_connected', False), getattr(file_net, 'sock', None) is not None if file_net else False,
            getattr(self, 'host', 'server'),
            getattr(self, 'port', DEFAULT_FILE_PORT - 2) + 2,
        )
        error = TimeoutError(
            f"Secondary lanes failed to bind within {timeout_val}s "
            f"(control={getattr(self, 'control_connected', False)}, data={getattr(self, 'data_connected', False)}, file={getattr(self, 'file_connected', False)})"
        )
        self.connect_error = str(error)
        self.disconnect(preserve_failure=True, error=error)
        self._report_connect(
            False,
            "Connection timed out before setup finished. "
            "Check the network and try again.",
        )

    def disconnect(self, preserve_failure=False, error=None):
        cancellation = getattr(self, 'transfer_cancellation', None)
        if cancellation is not None:
            cancellation.disconnect()
        observer = getattr(self, "browser_move_observer", None)
        if observer is not None:
            observer.stop()
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        browser_handoff = getattr(self, "browser_handoff_desktop", None)
        if browser_handoff is not None:
            browser_handoff.stop()
        self._stop_native_sender()
        self._clear_role_swap_state()
        capture = getattr(self, 'video_capture', None)
        if capture is not None:
            capture.cancel()
        self._release_all_injected_input()
        monitor = getattr(self, "display_monitor", None)
        if monitor is not None:
            monitor.stop()
        if getattr(self, 'is_active', False) and getattr(self, 'control_network', None) and getattr(self.control_network, 'connected', False):
            try:
                self.control_network.send_message({'type': 'switch_back', 'ratio': 0.5})
            except Exception:
                pass
        if hasattr(self, '_connect_lock'):
            with self._connect_lock:
                if self._disconnecting:
                    return False
                self._disconnecting = True
        elif self._disconnecting:
            return False
        else:
            self._disconnecting = True
        try:
            self.control_network.disconnect(
                preserve_failure=preserve_failure, error=error
            )
            if self.data_network is not None:
                self.data_network.disconnect(
                    preserve_failure=preserve_failure, error=error
                )
            self.file_network.close()
            return True
        finally:
            self._disconnecting = False

    def on_file_lane_offer(self, data):
        logger.info("[3/3] Received file_lane_offer for port %s (session %s)", data.get('port'), str(data.get('session_id'))[:8])
        def connect_file_lane():
            try:
                self._connect_file_lane(data)
            except Exception as error:
                logger.error(
                    "[3/3] Secure file lane connection failed (%s)",
                    error_name(error),
                )
                message = public_error_message(error, "secure file connection failed")
                self.connect_error = message
                self.disconnect(preserve_failure=True, error=error)
                self._report_connect(False, message)

        threading.Thread(target=connect_file_lane, daemon=True).start()

    def _connect_file_lane(self, data):
        port = data.get('port')
        session_id = data.get('session_id')
        session = self.control_network.session_info or {}
        token = session.get('file_token')
        if (not isinstance(port, int) or not isinstance(token, str)
                or session_id != session.get('session_id')):
            logger.error("[3/3] File lane offer malformed or session mismatched: port=%s, session_id=%s, token_len=%s", port, session_id, len(token) if token else 0)
            raise ValueError("file-lane offer is malformed")
        fingerprint = self.control_network.peer_certificate_fingerprint()
        logger.info("[3/3] Connecting file lane to %s:%d...", self.host, port)
        self.file_network.connect(self.host, port, fingerprint, token, session_id=session_id)
        self.file_connected = True
        logger.info("[3/3] File lane (port %d): CONNECTED", port)
        if self.control_connected and self.data_connected:
            self._maybe_finish_connect()

    def on_layout_config(self, data):
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        server_pos = data.get('position', 'right')
        server_w = data.get('server_width', 1920)
        server_h = data.get('server_height', 1080)
        
        logger.info(f"Received layout config. Client is positioned at server's {server_pos} ({server_w}x{server_h})")
        
        # Calculate resolution scaling ratios
        client_w = self.input_handler.screen_width
        client_h = self.input_handler.screen_height
        
        self.speed_scale_x = client_w / server_w
        self.speed_scale_y = client_h / server_h
        server_rect = _message_rect(data.get('server_rect'))
        client_rect = _message_rect(data.get('client_rect'))
        client_edge = data.get('client_edge')
        if (
            server_rect is not None
            and client_rect is not None
            and client_edge in {'left', 'right', 'top', 'bottom'}
        ):
            self.speed_scale_x = (
                (client_rect.right - client_rect.left)
                / (server_rect.right - server_rect.left)
            )
            self.speed_scale_y = (
                (client_rect.bottom - client_rect.top)
                / (server_rect.bottom - server_rect.top)
            )
            if hasattr(self.input_handler, 'set_client_topology_edge'):
                self.input_handler.set_client_topology_edge(
                    TopologyEdgeRegion(
                        source_machine_id='client',
                        source_display_id=data.get('client_display_id', 'client'),
                        source_side=client_edge,
                        destination_machine_id='server',
                        destination_display_id=data.get(
                            'server_display_id',
                            'server',
                        ),
                        destination_side=server_pos,
                        source_rect=client_rect,
                        destination_rect=server_rect,
                    )
                )
        logger.info(f"Resolution scaling factor calculated: X={self.speed_scale_x:.3f}, Y={self.speed_scale_y:.3f}")
        
        # Calculate our return edge (opposite of our position relative to server)
        # If client is to the right of server, return edge is left.
        # If client is below server (bottom), return edge is top.
        opposites = {
            'right': 'left',
            'left': 'right',
            'top': 'bottom',
            'bottom': 'top'
        }
        return_edge = opposites.get(server_pos, 'left')
        self.input_handler.set_layout(server_edge=server_pos, client_edge=return_edge)
        self.active_topology_config = dict(data)

    def on_topology_apply(self, data):
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        self._release_all_injected_input()
        self.is_active = False
        version = data.get('version')
        if type(version) is int:
            self.pending_topology = dict(data)
            self.control_network.send_message(
                {'type': 'topology_ack', 'version': version}
            )

    def on_topology_suspend(self, data):
        self._release_all_injected_input()
        self.is_active = False
        if hasattr(self.input_handler, 'set_client_topology_edges'):
            self.input_handler.set_client_topology_edges(())
        elif hasattr(self.input_handler, 'set_client_topology_edge'):
            self.input_handler.set_client_topology_edge(None)
        logger.info(
            "Input routing suspended by Server (%s)",
            data.get('reason', 'topology unavailable'),
        )
        return True

    def on_topology_commit(self, data):
        pending = self.pending_topology
        if pending is None or data.get('version') != pending.get('version'):
            return False
        previous = getattr(self, 'active_topology_config', None)
        self.on_layout_config(pending)
        self.pending_topology = None
        self.committed_topology = (pending.get('version'), previous)
        return self.control_network.send_message({
            'type': 'topology_commit_ack',
            'version': pending.get('version'),
        })

    def on_topology_rollback(self, data):
        pending = self.pending_topology
        version = data.get('version')
        if pending is not None and version == pending.get('version'):
            self.pending_topology = None
            return self.control_network.send_message({
                'type': 'topology_rollback_ack',
                'version': version,
            })
        committed = getattr(self, 'committed_topology', None)
        if committed is None or version != committed[0]:
            return False
        previous = committed[1]
        self.committed_topology = None
        if previous is None:
            self.active_topology_config = None
            self.input_handler.set_client_topology_edge(None)
        else:
            self.on_layout_config(previous)
        return self.control_network.send_message({
            'type': 'topology_rollback_ack',
            'version': version,
        })

    def on_topology_finalize(self, data):
        committed = getattr(self, 'committed_topology', None)
        if committed is None or data.get('version') != committed[0]:
            return False
        self.committed_topology = None
        return True

    def on_switch(self, data):
        handoff_id = data.get('handoff_id')
        if not isinstance(handoff_id, str) or not handoff_id:
            logger.warning("[cursor] Rejected switch without a valid handoff ID")
            return False
        current_topology = getattr(self, 'active_topology_config', None) or {}
        current_version = current_topology.get(
            'topology_version',
            current_topology.get('version'),
        )
        incoming_version = data.get('topology_version')
        logger.info(
            "[cursor] Switch received current_topology=%r incoming_topology=%r "
            "destination_display=%r destination_side=%r requested_position=%r",
            current_version,
            incoming_version,
            data.get('destination_display_id'),
            data.get('destination_side'),
            data.get('position'),
        )
        if (
            type(current_version) is int
            and incoming_version != current_version
        ):
            destination_display_id = data.get('destination_display_id')
            destination_side = data.get('destination_side')
            if (
                isinstance(destination_display_id, str)
                and destination_side in {'left', 'right', 'top', 'bottom'}
                and type(incoming_version) is int
            ):
                self.control_network.send_message({
                    'type': 'switch_back',
                    'source_display_id': destination_display_id,
                    'source_side': destination_side,
                    'ratio': data.get('ratio', 0.5),
                    'topology_version': incoming_version,
                })
            logger.warning(
                "[cursor] Switch rejected because Client topology=%r differs "
                "from Server topology=%r; ownership return requested",
                current_version,
                incoming_version,
            )
            return False
        logger.info("Server requested cursor ownership on this client.")
        direction = data.get('direction')
        ratio = data.get('ratio', 0.5)
        supplied_scale_x = data.get('scale_x')
        supplied_scale_y = data.get('scale_y')
        if isinstance(supplied_scale_x, (int, float)) and supplied_scale_x > 0:
            self.speed_scale_x = supplied_scale_x
        if isinstance(supplied_scale_y, (int, float)) and supplied_scale_y > 0:
            self.speed_scale_y = supplied_scale_y

        edge_regions = []
        for edge in data.get('destination_edges', ()):
            if not isinstance(edge, dict):
                continue
            edge_source_rect = _message_rect(edge.get('source_rect'))
            edge_destination_rect = _message_rect(edge.get('destination_rect'))
            source_side = edge.get('source_side')
            destination_side_value = edge.get('destination_side')
            if (
                edge_source_rect is None
                or edge_destination_rect is None
                or source_side not in {'left', 'right', 'top', 'bottom'}
                or destination_side_value not in {'left', 'right', 'top', 'bottom'}
            ):
                continue
            edge_regions.append(TopologyEdgeRegion(
                source_machine_id=edge.get('source_machine_id'),
                source_display_id=edge.get('source_display_id'),
                source_side=source_side,
                destination_machine_id=edge.get('destination_machine_id'),
                destination_display_id=edge.get('destination_display_id'),
                destination_side=destination_side_value,
                source_rect=edge_source_rect,
                destination_rect=edge_destination_rect,
            ))
        if edge_regions and hasattr(self.input_handler, 'set_client_topology_edges'):
            self.input_handler.set_client_topology_edges(edge_regions)
        
        destination_rect = _message_rect(data.get('destination_rect'))
        self._remote_control_rect = None
        self._remote_move_remainder = (0.0, 0.0)
        viewport = data.get('remote_viewport')
        if (destination_rect is not None and isinstance(viewport, list) and len(viewport) == 2):
            from app.remote_video import fit_rect, valid_size
            if valid_size(*viewport):
                source_size = (destination_rect.right - destination_rect.left,
                               destination_rect.bottom - destination_rect.top)
                _, _, fitted_width, fitted_height = fit_rect(viewport, source_size)
                self.speed_scale_x = source_size[0] / fitted_width
                self.speed_scale_y = source_size[1] / fitted_height
                self._remote_control_rect = destination_rect
                # Windows normally crosses internal Client monitors itself.
                # The remote viewport must hand off explicitly at its selected
                # monitor's edges, not a neighboring monitor's tolerance band.
                if hasattr(self.input_handler, 'set_client_topology_edges'):
                    self.input_handler.set_client_topology_edges(tuple(
                        edge for edge in edge_regions
                        if edge.source_display_id == data.get('destination_display_id')
                    ))
        destination_side = data.get('destination_side')
        source_rect = _message_rect(data.get('source_rect'))
        source_side = data.get('source_side')
        if (
            not edge_regions
            and destination_rect is not None
            and source_rect is not None
            and destination_side in {'left', 'right', 'top', 'bottom'}
            and source_side in {'left', 'right', 'top', 'bottom'}
            and hasattr(self.input_handler, 'set_client_topology_edge')
        ):
            self.input_handler.set_client_topology_edge(
                TopologyEdgeRegion(
                    source_machine_id='client',
                    source_display_id=data.get(
                        'destination_display_id',
                        'client',
                    ),
                    source_side=destination_side,
                    destination_machine_id='server',
                    destination_display_id=data.get(
                        'source_display_id',
                        'server',
                    ),
                    destination_side=source_side,
                    source_rect=destination_rect,
                    destination_rect=source_rect,
                )
            )
        supplied_position = data.get('position')
        if (
            isinstance(supplied_position, list)
            and len(supplied_position) == 2
            and all(type(value) is int for value in supplied_position)
        ):
            position = tuple(supplied_position)
        elif destination_rect is not None and destination_side in {
            'left', 'right', 'top', 'bottom'
        }:
            position = edge_entry_point(
                destination_rect,
                destination_side,
                ratio,
            )
        else:
            position = client_entry_position(
                direction,
                self.input_handler.screen_width,
                self.input_handler.screen_height,
                ratio,
            )
        observed_position = self.input_handler.inject_position(*position)
        logger.info(
            "[cursor] Switch accepted display=%r side=%r "
            "target=%s observed=%s edge_count=%d",
            data.get('destination_display_id'),
            destination_side,
            position,
            observed_position,
            len(edge_regions),
        )
        self.active_topology_config = dict(data)
        self.is_active = True
        try:
            acknowledged = bool(self.control_network.send_message({
                'type': 'switch_ack',
                'handoff_id': handoff_id,
                'topology_version': incoming_version,
            }))
        except Exception as exc:
            logger.warning(
                "[cursor] Switch acknowledgement failed (%s)",
                type(exc).__name__,
            )
            acknowledged = False
        if not acknowledged:
            self._release_all_injected_input()
            self.is_active = False
            if hasattr(self.input_handler, 'set_client_topology_edges'):
                self.input_handler.set_client_topology_edges(())
            elif hasattr(self.input_handler, 'set_client_topology_edge'):
                self.input_handler.set_client_topology_edge(None)
            return False
        self._apply_clipboard_offer_route()
        return True

    def on_mouse_position(self, data):
        if not self.is_active:
            return False
        x = data.get('x')
        y = data.get('y')
        if x is None or y is None:
            return False
        rect = getattr(self, '_remote_control_rect', None)
        if rect is not None:
            x = max(rect.left, min(rect.right - 1, int(x)))
            y = max(rect.top, min(rect.bottom - 1, int(y)))
        self.input_handler.inject_position(x, y)
        self.input_handler.check_edge_hit(x, y)
        return True

    def on_mouse_move(self, data):
        if not self.is_active:
            return False
        dx = data.get('dx', 0) * self.speed_scale_x
        dy = data.get('dy', 0) * self.speed_scale_y
        rect = getattr(self, '_remote_control_rect', None)
        if rect is not None:
            remainder_x, remainder_y = getattr(self, '_remote_move_remainder', (0.0, 0.0))
            total_x, total_y = dx + remainder_x, dy + remainder_y
            dx, dy = int(total_x), int(total_y)
            self._remote_move_remainder = (total_x - dx, total_y - dy)
            x, y = self.input_handler.mouse.position
            dx = max(rect.left, min(rect.right - 1, x + dx)) - x
            dy = max(rect.top, min(rect.bottom - 1, y + dy)) - y
        self.input_handler.inject_move(dx, dy)
        return True

    def on_mouse_move_batch(self, data):
        deltas = data.get('deltas')
        if (
            not isinstance(deltas, list)
            or not 1 <= len(deltas) <= 32
            or any(
                not isinstance(delta, (list, tuple))
                or len(delta) != 2
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    for value in delta
                )
                for delta in deltas
            )
        ):
            return False
        total_dx = sum(dx for dx, _ in deltas)
        total_dy = sum(dy for _, dy in deltas)
        return self.on_mouse_move({'dx': total_dx, 'dy': total_dy})

    def on_mouse_click(self, data):
        if not self.is_active:
            return False
        button_name = data.get('button')
        pressed = data.get('pressed')
        self.input_handler.inject_click(button_name, pressed)
        return True

    def on_mouse_scroll(self, data):
        if not self.is_active:
            return False
        dx = data.get('dx', 0)
        dy = data.get('dy', 0)
        self.input_handler.inject_scroll(dx, dy)
        return True

    def on_key_press(self, data):
        if not self.is_active:
            return False
        key_data = data.get('key')
        if key_data:
            self.input_handler.inject_key_press(key_data)
            return True
        return False

    def on_key_release(self, data):
        if not self.is_active:
            return False
        key_data = data.get('key')
        if key_data:
            self.input_handler.inject_key_release(key_data)
            return True
        return False

    def on_client_browser_edge_hit(self, direction, ratio, region=None):
        coordinator = getattr(self, 'browser_handoff_coordinator', None)
        desktop = getattr(coordinator, 'desktop', None)
        if (not self.is_active or region is None or coordinator is None
                or (desktop is not None and hasattr(desktop, "has_connections") and not desktop.has_connections)
                or not coordinator.move_tracker.has_active_move()):
            return False
        has_unclaimed = getattr(coordinator.move_tracker, 'has_unclaimed_active_move', None)
        if callable(has_unclaimed) and not has_unclaimed(browser_only=True):
            return True
        from app.browser_handoff.edge_band import configured_edge_region
        topology = getattr(self, 'active_topology_config', None) or {}
        version = topology.get('version', topology.get('topology_version'))
        gesture = coordinator.claim_edge(
            display_rect=region.source_rect,
            edge_region=configured_edge_region(region.source_rect, direction),
            source_display_id=region.source_display_id, source_side=direction,
            topology_version=version, capture_active=True)
        if gesture is not None:
            self.control_network.send_message(dict(type='browser_handoff_edge',
                source_display_id=region.source_display_id, source_side=direction, ratio=ratio,
                topology_version=version, gesture_id=gesture))
        return True

    def on_client_edge_hit(self, direction, ratio, region=None):
        with self._get_paste_route_lock():
            if not self.is_active:
                logger.info("browser_handoff stage=client_edge_ignored reason=not_active")
                return

            if region is not None or direction == self.input_handler.client_edge:
                paste_service = getattr(self, "file_paste_service", None)
                if (
                    paste_service is not None
                    and paste_service.destination_paste_active
                ):
                    logger.info(
                        "Ignoring return edge while the local paste destination is active."
                    )
                    return
                logger.info(f"Hit {direction} edge. Sending switch_back to server.")
                self.is_active = False
                self._stop_native_sender()
                browser_gesture_id = None
                if region is not None:
                    try:
                        from app.browser_handoff.edge_band import configured_edge_region
                        browser_gesture_id = self.browser_handoff_coordinator.claim_edge(
                            display_rect=region.source_rect,
                            edge_region=configured_edge_region(
                                region.source_rect,
                                region.source_side,
                            ),
                            source_display_id=region.source_display_id,
                            source_side=region.source_side,
                            topology_version=(
                                (getattr(self, "active_topology_config", None) or {}).get("version")
                                or (getattr(self, "active_topology_config", None) or {}).get("topology_version")
                            ),
                        )
                    except Exception as error:
                        logger.info(
                            "browser_handoff stage=client_edge_claim_exception reason=%s",
                            type(error).__name__,
                        )
                        browser_gesture_id = None
                logger.info(
                    "browser_handoff stage=client_edge_claimed gesture=%s direction=%s",
                    browser_gesture_id, direction,
                )
                coordinator = getattr(self, "paste_coordinator", None)
                if coordinator is not None:
                    coordinator.set_route(None, "client")
                self._release_all_injected_input()
                message = {
                    'type': 'switch_back',
                    'ratio': ratio,
                }
                if region is not None:
                    message.update(
                        {
                            'source_machine_id': region.source_machine_id,
                            'source_display_id': region.source_display_id,
                            'source_side': region.source_side,
                            'destination_display_id': region.destination_display_id,
                            'destination_side': region.destination_side,
                            'destination_rect': [
                                region.destination_rect.left,
                                region.destination_rect.top,
                                region.destination_rect.right,
                                region.destination_rect.bottom,
                            ],
                        }
                    )
                topology = getattr(self, 'active_topology_config', None) or {}
                version = topology.get('topology_version', topology.get('version'))
                if type(version) is int:
                    message['topology_version'] = version
                if browser_gesture_id is not None:
                    message['gesture_id'] = browser_gesture_id
                self.control_network.send_message(message)

    def _send_browser_candidate(self, candidate):
        message = {"type": "browser_handoff_candidate", "candidate": dict(candidate)}
        try:
            sent = bool(self.control_network.send_message(message))
        except Exception as error:
            logger.info(
                "browser_handoff stage=candidate_transport_exception reason=%s",
                type(error).__name__,
            )
            return False
        logger.info(
            "browser_handoff stage=candidate_transport_sent gesture=%s sent=%s",
            candidate.get("gesture_id"), sent,
        )
        return sent

    def on_local_copy(self, snapshot):
        work = {"snapshot": snapshot}
        state = getattr(self, "clipboard_offer_state", None)
        if (
            state is not None
            and state.current_offer is not None
            and state.current_offer.source == "client"
            and state.current_offer.kind == "ordinary"
        ):
            work["offer"] = state.current_offer
        queued = self.clipboard_sender.submit(work)
        logger.info(
            "Clipboard snapshot queued (role=client formats=%s bytes=%d queued=%s)",
            ",".join(entry.kind for entry in snapshot.entries),
            sum(len(entry.data) for entry in snapshot.entries),
            queued,
        )
        return queued

    def _send_clipboard_snapshot(self, work):
        snapshot = work["snapshot"]
        payload = encode_clipboard_message(snapshot)
        offer = work.get("offer")
        if offer is not None:
            payload["offer"] = offer.to_message()
            source_sequence = offer.sequence
        else:
            source_sequence = self._next_clipboard_source_sequence()
        payload["source_sequence"] = source_sequence
        payload["source_id"] = getattr(
            self,
            "machine_id",
            getattr(self, "windows_name", "client"),
        )
        sent = self.data_network is not None and self.data_network.send_message(payload)
        logger.info(
            "Clipboard snapshot sent (role=client formats=%s bytes=%d delivered=%s)",
            ",".join(entry.kind for entry in snapshot.entries),
            sum(len(entry.data) for entry in snapshot.entries),
            sent,
        )
        return sent

    def on_remote_copy(self, data):
        if not isinstance(data, dict):
            return False
        revision = data.get("cluster_revision")
        if type(revision) is not int or revision < 1:
            logger.info("Unversioned clipboard snapshot discarded (role=client)")
            return False
        if revision <= getattr(self, "_last_clipboard_cluster_revision", 0):
            logger.info("Stale clipboard snapshot discarded (role=client)")
            return False
        offer_data = data.get("offer")
        state = self._get_clipboard_offer_state()
        source_sequence = data.get("source_sequence")
        kind = "ordinary"
        if isinstance(offer_data, dict):
            source_sequence = offer_data.get("sequence", source_sequence)
            kind = offer_data.get("kind", kind)
        if not state.accept_cluster(
            revision,
            "server",
            kind,
            source_sequence,
            session_id=self._clipboard_session_id(),
        ):
            logger.info("Stale clipboard snapshot discarded (role=client)")
            return False
        payload = self._accepted_clipboard_payload(data)
        if payload is None:
            logger.info("Stale clipboard snapshot discarded (role=client)")
            return False
        payload = {
            key: value
            for key, value in payload.items()
            if key in {"type", "version", "formats"}
        }
        logger.info("Clipboard snapshot received (role=client)")
        injected = self.clipboard.inject(payload)
        if injected is not False:
            self._last_clipboard_cluster_revision = revision
        return injected

    def _next_clipboard_source_sequence(self):
        sequence = getattr(self, "_clipboard_source_sequence", 0) + 1
        self._clipboard_source_sequence = sequence
        return sequence

    def _accepted_clipboard_payload(self, data):
        offer_data = data.get("offer") if isinstance(data, dict) else None
        if offer_data is None:
            return data
        state = self._get_clipboard_offer_state()
        if not state.accept_snapshot(offer_data):
            return None
        self._apply_clipboard_offer_route()
        payload = dict(data)
        payload.pop("offer", None)
        return payload

    def _clipboard_session_id(self):
        network = getattr(self, "control_network", None)
        session = getattr(network, "session_info", None) or {}
        return session.get("session_id") or getattr(network, "session_id", None)

    def _get_clipboard_offer_state(self):
        state = getattr(self, "clipboard_offer_state", None)
        if state is None:
            state = ClipboardOfferState("client")
            self.clipboard_offer_state = state
        session_id = self._clipboard_session_id()
        if session_id and state.session_id != session_id:
            state.start_session(session_id)
        return state

    def _apply_clipboard_offer_route(self):
        state = self._get_clipboard_offer_state()
        offer = state.current_offer if getattr(self, "is_active", False) else None
        return self.paste_coordinator.set_route(offer, "client")

    def on_local_clipboard_offer(self, kind, sequence):
        self._clipboard_source_sequence = max(
            sequence,
            getattr(self, "_clipboard_source_sequence", 0),
        )
        state = self._get_clipboard_offer_state()
        if state.session_id is None:
            return False
        offer = state.observe_local(kind, sequence)
        self._apply_clipboard_offer_route()
        return self.control_network.send_message(offer.to_message())

    def on_remote_clipboard_offer(self, data):
        state = self._get_clipboard_offer_state()
        cluster_revision = (
            data.get("cluster_revision") if isinstance(data, dict) else None
        )
        if type(cluster_revision) is int:
            accepted = state.accept_cluster(
                cluster_revision,
                "server",
                data.get("kind"),
                data.get("sequence"),
                session_id=self._clipboard_session_id(),
            )
        else:
            accepted = state.accept_remote(data)
        if accepted:
            self._apply_clipboard_offer_route()
        return accepted

    def on_file_paste_intent(self, data):
        clipboard = getattr(self, "clipboard", None)
        refresh = getattr(clipboard, "refresh_offer", None)
        refreshed_kind = refresh() if refresh is not None else "legacy"
        if refreshed_kind is None:
            logger.info(
                "Paste deferred because the client clipboard could not be read"
            )
            return False
        state = getattr(self, "clipboard_offer_state", None)
        if (
            state is not None
            and state.current_offer is not None
            and state.should_transfer_to("client")
        ):
            return self._request_remote_file_paste()
        return self._inject_native_paste()

    def _inject_native_paste(self):
        key_data = {"type": "char", "value": "v"}
        try:
            self.input_handler.inject_key_press(key_data)
        finally:
            self.input_handler.inject_key_release(key_data)
        return True

    def _request_remote_file_paste(self):
        with self._get_paste_route_lock():
            return self.file_paste_service.request_paste()

    def on_file_manifest_request(self, data):
        self.file_paste_service.queue_manifest_request(data)

    def on_file_manifest_response(self, data):
        self.file_paste_service.on_manifest_response(data)

    def on_file_manifest_failed(self, data):
        self.file_paste_service.on_manifest_failed(data)

    def on_file_manifest_ack(self, data):
        self.file_paste_service.on_manifest_ack(data)

    def _stop_native_sender(self):
        sender = getattr(self, '_native_sender', None)
        if sender is not None:
            try:
                sender.stop()
                sender.destroy()
            except Exception:
                pass
            self._native_sender = None
        self._native_stream_id = None

    def _get_display_index(self, display_id):
        group = getattr(self, 'display_group', None)
        if group is not None and hasattr(group, 'displays'):
            for idx, display in enumerate(group.displays):
                if display.display_id == display_id:
                    return idx
        return 0

    def on_stream_start(self, data):
        session_id = data.get('session_id')
        stream_id = data.get('stream_id')
        udp_port = data.get('udp_port')
        display_id = data.get('display_id')
        encoded_key = data.get('stream_key')
        fps = data.get('fps', 60)
        bitrate_kbps = data.get('bitrate_kbps', 10000)

        # Authentication check: only active authenticated control connection can start stream
        if not getattr(self, 'is_active', False) or not self.control_network.authenticated:
            self.control_network.send_message({
                'type': 'stream_started',
                'session_id': session_id,
                'stream_id': stream_id,
                'success': False,
                'error': 'not_authenticated',
            })
            return

        from app.native_streamer import is_native_streaming_supported, NativeStreamerSender
        if not is_native_streaming_supported():
            self.control_network.send_message({
                'type': 'stream_started',
                'session_id': session_id,
                'stream_id': stream_id,
                'success': False,
                'error': 'native_not_supported',
            })
            return

        try:
            if not isinstance(encoded_key, str):
                raise ValueError("missing stream key")
            stream_key = base64.b64decode(encoded_key, validate=True)
            if len(stream_key) != 32:
                raise ValueError("stream key must be 32 bytes")
            if isinstance(udp_port, bool) or type(udp_port) is not int or not (1 <= udp_port <= 65535):
                raise ValueError("invalid udp_port")
            if isinstance(fps, bool) or type(fps) is not int or not (1 <= fps <= 240):
                raise ValueError("invalid fps")
            if isinstance(bitrate_kbps, bool) or type(bitrate_kbps) is not int or not (500 <= bitrate_kbps <= 100000):
                raise ValueError("invalid bitrate_kbps")

            display_index = self._get_display_index(display_id)
            peer_ip = None
            sock = getattr(self.control_network, 'sock', None)
            if sock is not None:
                try:
                    raw_peer = sock.getpeername()[0]
                    peer_ip = ipaddress.IPv4Address(raw_peer).compressed
                except Exception:
                    peer_ip = None
            server_ip = (
                data.get('server_ip')
                or peer_ip
                or getattr(self.control_network, 'host', None)
                or getattr(self, 'host', '127.0.0.1')
            )
            try:
                server_ip = ipaddress.IPv4Address(str(server_ip).strip()).compressed
            except (ipaddress.AddressValueError, ValueError) as exc:
                raise ValueError("invalid server_ip") from exc
            if peer_ip is not None and server_ip != peer_ip:
                raise ValueError("stream target must match authenticated server")

            self._stop_native_sender()

            def on_native_sender_event(code, msg):
                from app.native_streamer import STREAMER_EVENT_ERROR, STREAMER_EVENT_STARTED, STREAMER_EVENT_STOPPED
                if code == STREAMER_EVENT_ERROR:
                    logger.warning("Native streamer sender error (%d): %s", code, msg)
                elif code == STREAMER_EVENT_STARTED:
                    logger.info("Native streamer sender started: %s", msg)
                elif code == STREAMER_EVENT_STOPPED:
                    logger.info("Native streamer sender stopped: %s", msg)

            sender = NativeStreamerSender(on_event=on_native_sender_event)
            client_cursor = data.get('client_cursor') is True
            if client_cursor and not sender.enable_client_cursor():
                sender.destroy()
                raise RuntimeError("Client cursor requires the updated streamer")
            max_width = data.get('max_width')
            max_height = data.get('max_height')
            if (type(max_width) is int and type(max_height) is int
                    and 0 < max_width <= 8192 and 0 < max_height <= 8192):
                if hasattr(sender, 'set_target_size'):
                    sender.set_target_size(max_width, max_height)
            fec_requested = data.get('fec') is True
            fec_active = False
            if fec_requested and hasattr(sender, 'set_fec'):
                fec_active = bool(sender.set_fec(True))
            started = sender.start(
                display_index=display_index,
                target_ip=server_ip,
                target_port=udp_port,
                session_key=stream_key,
                fps=fps,
                bitrate_kbps=bitrate_kbps,
            )
            if not started:
                sender.destroy()
                raise RuntimeError("Native sender start returned False")

            self._native_sender = sender
            self._native_stream_id = stream_id
            self.control_network.send_message({
                'type': 'stream_started',
                'session_id': session_id,
                'stream_id': stream_id,
                'success': True,
                'client_cursor': client_cursor,
                'fec': fec_active,
            })
            logger.info("Native streaming sender started on display %d -> %s:%d (fec=%s)",
                        display_index, server_ip, udp_port, fec_active)
        except Exception as exc:
            logger.warning("Failed to start native streaming sender (%s)", error_name(exc))
            self.control_network.send_message({
                'type': 'stream_started',
                'session_id': session_id,
                'stream_id': stream_id,
                'success': False,
                'error': str(exc) if isinstance(exc, ValueError) else error_name(exc),
            })

    def on_stream_stop(self, data):
        self._stop_native_sender()
        logger.info("Native streaming sender stopped")

    def on_stream_keyframe_request(self, data):
        sender = getattr(self, '_native_sender', None)
        if sender is not None:
            try:
                sender.request_keyframe()
            except Exception as exc:
                logger.debug("Failed to request keyframe on native sender: %s", exc)

    def on_stream_bitrate(self, data):
        if not getattr(self, 'is_active', False) or not getattr(self.control_network, 'authenticated', False):
            return False
        sender = getattr(self, '_native_sender', None)
        if sender is None:
            return False
        stream_id = data.get('stream_id')
        active_id = getattr(self, '_native_stream_id', None)
        if stream_id is not None and active_id is not None and stream_id != active_id:
            return False
        bitrate_kbps = data.get('bitrate_kbps')
        if isinstance(bitrate_kbps, bool) or type(bitrate_kbps) is not int or not (500 <= bitrate_kbps <= 100000):
            return False
        if hasattr(sender, 'set_bitrate'):
            return bool(sender.set_bitrate(bitrate_kbps))
        return False

    def _get_role_swap_lock(self):
        lock = self.__dict__.get("_role_swap_lock")
        if lock is None:
            lock = threading.Lock()
            self._role_swap_lock = lock
        return lock

    def _clear_role_swap_state(self):
        lock = self._get_role_swap_lock()
        with lock:
            was_available = bool(self.__dict__.get("role_swap_available", False))
            self.role_swap_available = False
            self._pending_role_swap = None
        if was_available:
            callback = self.__dict__.get("on_role_swap_availability_changed")
            if callable(callback):
                try:
                    callback(False)
                except Exception as error:
                    logger.debug("Could not notify role swap availability (%s)", error_name(error))

    def on_role_swap_availability(self, data):
        available = bool(isinstance(data, dict) and data.get("available") is True)
        with self._get_role_swap_lock():
            self.role_swap_available = available
        callback = self.__dict__.get("on_role_swap_availability_changed")
        if callable(callback):
            try:
                callback(available)
            except Exception as error:
                logger.debug("Could not notify role swap availability (%s)", error_name(error))
        return available

    def request_role_swap(self):
        if not getattr(self, "control_connected", False):
            return False
        if not bool(self.__dict__.get("role_swap_available", False)):
            return False
        with self._get_role_swap_lock():
            if self.__dict__.get("_pending_role_swap") is not None:
                return False
        return bool(self.control_network.send_message({"type": "role_swap_request"}))

    def pause_for_role_swap(self):
        self._release_all_injected_input()
        self.is_active = False
        self._stop_native_sender()
        capture = getattr(self, "video_capture", None)
        if capture is not None:
            capture.cancel()
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        input_handler = getattr(self, "input_handler", None)
        if input_handler is not None:
            if hasattr(input_handler, "set_client_topology_edges"):
                input_handler.set_client_topology_edges(())
            elif hasattr(input_handler, "set_client_topology_edge"):
                input_handler.set_client_topology_edge(None)

    def _restore_edges_after_role_swap_abort(self):
        config = getattr(self, "active_topology_config", None)
        if config is not None:
            self.on_layout_config(config)

    def _default_role_swap_prepare_response(self, prepared):
        port = getattr(self, "port", None)
        if type(port) is not int or not (1 <= port <= 65533):
            return {"accepted": False, "reason": "invalid_port"}
        if (
            not getattr(self, "password", "")
            and getattr(self, "configured_network", None) is None
            and not (isinstance(prepared, dict) and prepared.get("swap_secret"))
        ):
            return {"accepted": False, "reason": "no_password"}
        identity = load_identity()
        local_mac = None
        sock = getattr(self.control_network, "sock", None)
        if sock is not None:
            try:
                local_ip = sock.getsockname()[0]
                if is_lan_ipv4(local_ip):
                    local_mac = local_mac_for_ip(local_ip)
            except OSError:
                local_mac = None
        return {
            "accepted": True,
            "server_port": port,
            "server_fingerprint": identity.fingerprint,
            "server_mac_address": local_mac,
        }

    def on_role_swap_prepare_message(self, data):
        raw_swap_id = data.get("swap_id") if isinstance(data, dict) else None
        try:
            parsed = validate_role_swap_prepare(data)
        except ValueError:
            payload = {"type": "role_swap_rejected", "reason": "unsupported"}
            if isinstance(raw_swap_id, str) and raw_swap_id.strip():
                payload["swap_id"] = raw_swap_id.strip()
            self.control_network.send_message(payload)
            return False

        swap_id = parsed["swap_id"]
        raw_swap_secret = data.get("swap_secret")
        if isinstance(raw_swap_secret, str) and 1 <= len(raw_swap_secret) <= 256:
            parsed["swap_secret"] = raw_swap_secret
        if getattr(self, "_disconnecting", False) or not getattr(self, "control_connected", False):
            self.control_network.send_message(
                {"type": "role_swap_rejected", "swap_id": swap_id, "reason": "disconnected"}
            )
            return False
        with self._get_role_swap_lock():
            if self.__dict__.get("_pending_role_swap") is not None:
                self.control_network.send_message(
                    {"type": "role_swap_rejected", "swap_id": swap_id, "reason": "busy"}
                )
                return False

        self.pause_for_role_swap()
        handler = self.__dict__.get("on_role_swap_prepare")
        try:
            response = (
                handler(parsed)
                if callable(handler)
                else self._default_role_swap_prepare_response(parsed)
            )
        except Exception as error:
            logger.error("Role swap prepare handler failed (%s)", error_name(error))
            response = {"accepted": False, "reason": "cancelled"}

        if not isinstance(response, dict) or response.get("accepted") is not True:
            raw_reason = response.get("reason") if isinstance(response, dict) else None
            reason = raw_reason if raw_reason in ROLE_SWAP_REASONS else "cancelled"
            self._restore_edges_after_role_swap_abort()
            self.control_network.send_message(
                {"type": "role_swap_rejected", "swap_id": swap_id, "reason": reason}
            )
            return False

        server_port = response.get("server_port")
        server_fp = normalize_fingerprint(response.get("server_fingerprint"))
        if type(server_port) is not int or not (1 <= server_port <= 65533) or server_fp is None:
            self._restore_edges_after_role_swap_abort()
            self.control_network.send_message(
                {"type": "role_swap_rejected", "swap_id": swap_id, "reason": "unsupported"}
            )
            return False

        server_mac = (
            normalize_mac(response["server_mac_address"])
            if response.get("server_mac_address") is not None
            else None
        )
        session_info = getattr(self.control_network, "session_info", None) or {}
        pending = {
            "swap_id": swap_id,
            "server_port": server_port,
            "server_fingerprint": server_fp,
            "server_mac_address": server_mac,
            "layout_plan": parsed["layout"],
            "peer_machine_id": parsed["server_machine_id"],
            "peer_windows_name": parsed["server_windows_name"],
            "peer_mac": parsed["server_mac_address"] or normalize_mac(session_info.get("server_mac_address")),
            "password": self.password or parsed.get("swap_secret") or "",
        }
        with self._get_role_swap_lock():
            self._pending_role_swap = pending

        accept_msg = {
            "type": "role_swap_accept",
            "swap_id": swap_id,
            "server_port": server_port,
            "server_fingerprint": server_fp,
            "server_machine_id": self.machine_id,
            "server_windows_name": self.windows_name,
        }
        if server_mac is not None:
            accept_msg["server_mac_address"] = server_mac
        if not self.control_network.send_message(accept_msg):
            with self._get_role_swap_lock():
                if self.__dict__.get("_pending_role_swap") is pending:
                    self._pending_role_swap = None
            return False
        return True

    def on_role_swap_commit_message(self, data):
        if not isinstance(data, dict):
            return False
        swap_id = data.get("swap_id")
        with self._get_role_swap_lock():
            pending = self.__dict__.get("_pending_role_swap")
            if pending is None or pending.get("swap_id") != swap_id:
                return False
            self._pending_role_swap = None
        try:
            self.control_network.send_message(
                {"type": "role_swap_commit_ack", "swap_id": swap_id}
            )
        except Exception:
            pass
        callback = self.__dict__.get("on_role_swap_commit")
        if callable(callback):
            callback(pending)
        return True

    def on_role_swap_abort_message(self, data):
        if not isinstance(data, dict):
            return False
        swap_id = data.get("swap_id")
        raw_reason = data.get("reason")
        reason = raw_reason if raw_reason in ROLE_SWAP_REASONS else "cancelled"
        cleared = False
        with self._get_role_swap_lock():
            pending = self.__dict__.get("_pending_role_swap")
            if pending is not None and (swap_id is None or pending.get("swap_id") == swap_id):
                self._pending_role_swap = None
                cleared = True
        if cleared:
            self._restore_edges_after_role_swap_abort()
        callback = self.__dict__.get("on_role_swap_aborted")
        if callable(callback):
            callback(reason)
        return True

    def on_role_swap_rejected_message(self, data):
        raw_reason = data.get("reason") if isinstance(data, dict) else None
        reason = raw_reason if raw_reason in ROLE_SWAP_REASONS else "cancelled"
        callback = self.__dict__.get("on_role_swap_rejected")
        if callable(callback):
            callback(reason)
        return True

    # ------------------------------------------------------------------
    # Configured Networks client-side enrollment
    # ------------------------------------------------------------------

    def _get_cn_store(self):
        store = self.__dict__.get("configured_network_store")
        if store is None:
            from app.configured_networks import ConfiguredNetworkStore

            store = ConfiguredNetworkStore()
            self.configured_network_store = store
        return store

    def _load_configured_signing_key(self):
        loader = self.__dict__.get("signing_key_loader")
        if callable(loader):
            return loader()
        return self._get_cn_store().load_or_create_signing_key()

    def request_configured_network(self, network_name=None):
        if not getattr(self, "control_connected", False):
            return False
        payload = {"type": "configured_network_request"}
        if isinstance(network_name, str) and network_name.strip():
            payload["network_name"] = network_name.strip()[:80]
        return bool(self.control_network.send_message(payload))

    def on_configured_network_enroll_prepare(self, data):
        from app.configured_networks import sign_enroll_pop

        if not isinstance(data, dict):
            return False
        enroll_id = data.get("enroll_id")
        server_id = data.get("server_machine_id")
        server_pub = data.get("server_public_key")
        server_fp = normalize_fingerprint(data.get("server_cert_fingerprint"))
        port = data.get("port")
        if (
            not isinstance(enroll_id, str) or not enroll_id.strip()
            or not isinstance(server_id, str) or not server_id.strip()
            or not isinstance(server_pub, str) or not server_pub.strip()
            or server_fp is None
            or type(port) is not int or not (1 <= port <= 65532)
        ):
            self.control_network.send_message({
                "type": "configured_network_rejected",
                "enroll_id": enroll_id,
                "reason": "invalid_prepare",
            })
            return False
        try:
            live_fp = self.control_network.peer_certificate_fingerprint().lower()
        except Exception:
            live_fp = None
        if live_fp is None or live_fp != server_fp:
            self.control_network.send_message({
                "type": "configured_network_rejected",
                "enroll_id": enroll_id,
                "reason": "identity_changed",
            })
            return False
        try:
            client_priv, client_pub = self._load_configured_signing_key()
            client_cert_fp = load_identity().fingerprint.lower()
            pop_sig = sign_enroll_pop(
                client_priv,
                enroll_id=enroll_id,
                client_machine_id=self.machine_id,
                client_public_key=client_pub,
                client_cert_fp=client_cert_fp,
            )
        except Exception as error:
            logger.error("Could not prepare configured network enrollment (%s)", error_name(error))
            self.control_network.send_message({
                "type": "configured_network_rejected",
                "enroll_id": enroll_id,
                "reason": "local_key_error",
            })
            return False

        client_mac = None
        sock = getattr(self.control_network, "sock", None)
        if sock is not None:
            try:
                local_ip = sock.getsockname()[0]
                if is_lan_ipv4(local_ip):
                    client_mac = local_mac_for_ip(local_ip)
            except OSError:
                client_mac = None

        lock = self.__dict__.get("_cn_enroll_lock") or threading.Lock()
        self._cn_enroll_lock = lock
        with lock:
            self._pending_cn_enrollment = {
                "enroll_id": enroll_id,
                "server_machine_id": server_id.strip(),
                "server_public_key": server_pub.strip().lower(),
                "server_cert_fingerprint": server_fp,
                "client_public_key": client_pub.lower(),
                "port": port,
            }
        offer = {
            "type": "configured_network_enroll_offer",
            "enroll_id": enroll_id,
            "machine_id": self.machine_id,
            "windows_name": self.windows_name,
            "public_key": client_pub,
            "cert_fingerprint": client_cert_fp,
            "pop_sig": pop_sig,
        }
        if client_mac is not None:
            offer["mac_address"] = client_mac
        return bool(self.control_network.send_message(offer))

    def on_configured_network_enroll_commit(self, data):
        from app.configured_networks import ConfiguredNetwork, verify_enroll_bundle

        if not isinstance(data, dict):
            return False
        enroll_id = data.get("enroll_id")
        lock = self.__dict__.get("_cn_enroll_lock") or threading.Lock()
        self._cn_enroll_lock = lock
        with lock:
            pending = self.__dict__.get("_pending_cn_enrollment")
            if pending is None or pending.get("enroll_id") != enroll_id:
                return False
            self._pending_cn_enrollment = None
        raw_net = data.get("network")
        server_sig = data.get("server_sig")
        if not verify_enroll_bundle(
            pending["server_public_key"],
            enroll_id=enroll_id,
            network_dict=raw_net,
            signature_b64=server_sig,
        ):
            self.control_network.send_message({
                "type": "configured_network_rejected",
                "enroll_id": enroll_id,
                "reason": "invalid_signature",
            })
            return False
        try:
            network = ConfiguredNetwork.from_dict(raw_net)
            server_member = network.server_member()
            self_member = network.member_by_id(self.machine_id)
            if (
                server_member.machine_id != pending["server_machine_id"]
                or server_member.public_key != pending["server_public_key"]
                or server_member.cert_fingerprint != pending["server_cert_fingerprint"]
                or network.port != pending["port"]
                or self_member is None
                or self_member.role != "client"
                or self_member.public_key != pending["client_public_key"]
            ):
                raise ValueError("enrollment bundle mismatch")
            stored = self._get_cn_store().upsert_network(network)
            self.configured_network = stored
        except Exception as error:
            logger.error("Could not persist configured network (%s)", error_name(error))
            self.control_network.send_message({
                "type": "configured_network_rejected",
                "enroll_id": enroll_id,
                "reason": "validation_failed",
            })
            return False

        self.control_network.send_message({
            "type": "configured_network_enroll_ack",
            "enroll_id": enroll_id,
            "network_id": stored.network_id,
        })
        self._last_cn_enroll_silent = bool(data.get("silent", False))
        callback = self.__dict__.get("on_configured_network_enrolled")
        if callable(callback):
            try:
                callback(stored)
            except Exception as error:
                logger.debug("Configured network enrolled callback failed (%s)", error_name(error))
        return True

    def on_configured_network_topology_sync(self, data):
        from app.configured_networks import verify_topology_sync

        if not isinstance(data, dict):
            return False
        network_id = data.get("network_id")
        topology = data.get("topology")
        updated_at = data.get("updated_at")
        server_sig = data.get("server_sig")
        if (
            not isinstance(network_id, str) or not network_id.strip()
            or (topology is not None and not isinstance(topology, dict))
            or isinstance(updated_at, bool) or not isinstance(updated_at, (int, float))
            or not isinstance(server_sig, str) or not server_sig.strip()
        ):
            return False
        store = self._get_cn_store()
        network = store.find_network(network_id)
        if network is None or network.local_role(self.machine_id) != "client":
            return False
        server_member = network.server_member()
        try:
            live_fp = self.control_network.peer_certificate_fingerprint().lower()
        except Exception:
            live_fp = None
        if live_fp is None or not hmac.compare_digest(live_fp, server_member.cert_fingerprint.lower()):
            return False
        if not verify_topology_sync(
            server_member.public_key,
            network_id=network.network_id,
            topology_dict=topology,
            updated_at=updated_at,
            signature_b64=server_sig,
        ):
            return False
        if not store.update_topology(network.network_id, topology):
            return False
        refreshed = store.find_network(network.network_id)
        if refreshed is not None:
            self.configured_network = refreshed
        return True

    def on_configured_network_rejected_message(self, data):
        reason = data.get("reason") if isinstance(data, dict) else "rejected"
        callback = self.__dict__.get("on_configured_network_rejected")
        if callable(callback):
            try:
                callback(str(reason)[:64] if reason else "rejected")
            except Exception:
                pass
        return True
