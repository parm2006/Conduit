import logging
import os
import secrets
import socket
import threading
import time
import uuid
from pathlib import Path
from app.network import NetworkServer
from app.crypto import load_identity
from app.session import SessionRegistry
from app.file_transfer.transport import FileLaneServer
from app.file_transfer.paste_coordinator import ClipboardOfferState, PasteCoordinator
from app.file_transfer.hotkey import WindowsPasteHotkeyMonitor
from app.file_transfer.paste_service import FilePasteService
from app.file_transfer.publisher import VirtualPastePublisher
from app.file_transfer.receiver import TransferReceiver
from app.file_transfer.selection import snapshot_selection
from app.file_transfer.sender import TransferSender
from app.file_transfer.controller import TransferController
from app.file_transfer.cancellation import TransferCancellation
from app.file_transfer.cluster_router import (
    ClusterCommandBroadcaster,
    ClusterFileRouter,
    ServerClusterFileLane,
)
from app.input_handler import InputHandler
from app.clipboard_handler import ClipboardHandler
from app.clipboard_formats import decode_clipboard_message, encode_clipboard_message
from app.clipboard_hub import ClipboardHub
from app.latest_wins_sender import LatestWinsSender
from app.safe_errors import error_name
from app.wire_stealth import PeerAuthGuard
from app.global_hotkey import GlobalHotkeyMonitor
from app.ports import DEFAULT_BASE_PORT
from app.input_router import InputRouter, LocalServer
from app.machine_identity import windows_machine_id
from app.machine_network import (
    LanDiscoveryResponder,
    is_lan_ipv4,
    local_mac_for_ip,
    local_macs,
    normalize_mac,
)
from app.role_swap import (
    ROLE_SWAP_COMMIT_ACK_TIMEOUT,
    ROLE_SWAP_PREPARE_TIMEOUT,
    ROLE_SWAP_REASONS,
    RoleSwapOutcome,
    is_one_to_one_server,
    validate_role_swap_accept,
)
from app.browser_handoff.desktop import BrowserHandoffDesktop
from app.browser_handoff.endpoint import report_source_result
from app.browser_handoff.cluster_router import ClusterBrowserRouter
from app.browser_handoff.coordinator import BrowserHandoffCoordinator
from app.browser_handoff.windows_drag import WinEventMoveObserver
from app.display_topology import NativeRect

logger = logging.getLogger(__name__)


from app.browser_handoff.bounds import browser_bounds_to_physical as _browser_bounds_to_physical
from app.browser_handoff.launcher import (
    BrowserWakeController,
    foreground_window_is_chrome_or_self,
)


class _ServerInputEffects:
    def __init__(self, server):
        self.server = server

    def release_local_input(self):
        self.server.pressed_keys.clear()

    def begin_remote_capture(self, session_id):
        if getattr(self.server, "routing_suspended", False):
            return False
        self.server.input_handler.stop()
        if getattr(self.server, "routing_suspended", False):
            return False
        self.server.input_handler.start_keyboard_capture()
        start_mouse_buttons = getattr(self.server.input_handler, "start_mouse_button_capture", None)
        if callable(start_mouse_buttons):
            start_mouse_buttons()
        self._notify_capture_ui(self.server.on_capture_start, "start")
        return True

    def restore_local(self, position):
        self._restore_local(position, start_edges=True)

    def restore_paused(self, position):
        self._restore_local(position, start_edges=False)

    def _restore_local(self, position, *, start_edges):
        self.server.input_handler.stop_keyboard_capture()
        stop_mouse_buttons = getattr(self.server.input_handler, "stop_mouse_button_capture", None)
        if callable(stop_mouse_buttons):
            stop_mouse_buttons()
        self._notify_capture_ui(self.server.on_capture_stop, "stop")
        if position is not None:
            self.server.input_handler.inject_position(*position)
        if start_edges and not getattr(self.server, "routing_suspended", False):
            self.server.input_handler.start_edge_detection()

    @staticmethod
    def _notify_capture_ui(callback, phase):
        if callback is None:
            return

        def notify():
            try:
                callback()
            except Exception as error:
                logger.debug(
                    "Could not notify capture UI during %s (%s)",
                    phase,
                    error_name(error),
                )

        # Tk callbacks can synchronously wait for the GUI thread. They are
        # cosmetic and must never hold up cursor ownership or the control
        # lane's heartbeat processing.
        threading.Thread(
            target=notify,
            name=f"capture-ui-{phase}",
            daemon=True,
        ).start()


class _ServerClusterControl:
    def __init__(self, server):
        self.server = server

    def send_message(self, message):
        return self.server._handle_cluster_file_control(
            self.server.server_machine_id,
            message,
        )


class ConduitServer:
    def __init__(
        self,
        password=None,
        port=DEFAULT_BASE_PORT,
        on_capture_start=None,
        on_capture_stop=None,
        on_transfer_status=None,
        on_app_shutdown=None,
        on_topology_edit_cancel=None,
        on_role_swap_availability_changed=None,
        on_role_swap_requested=None,
        allow_password_auth=True,
        configured_network_store=None,
        configured_network_id=None,
        on_configured_network_request=None,
        signing_key_loader=None,
        on_peer_ip_blocked=None,
    ):
        self.on_capture_start = on_capture_start
        self.on_capture_stop = on_capture_stop
        self.on_app_shutdown = on_app_shutdown
        self.on_topology_edit_cancel = on_topology_edit_cancel
        self.on_role_swap_availability_changed = on_role_swap_availability_changed
        self.on_role_swap_requested = on_role_swap_requested
        self.on_configured_network_request = on_configured_network_request
        self.on_peer_ip_blocked = on_peer_ip_blocked
        self.allow_password_auth = bool(allow_password_auth)
        self.configured_network_store = configured_network_store
        self.configured_network_id = configured_network_id
        self.signing_key_loader = signing_key_loader
        self.auth_guard = PeerAuthGuard(on_ip_blocked=self._handle_peer_ip_blocked)
        
        self.identity = load_identity()
        self.session_registry = SessionRegistry(
            password,
            allow_password_auth=self.allow_password_auth,
        )
        self.server_machine_id = windows_machine_id()
        self.server_windows_name = socket.gethostname()
        self.control_network = NetworkServer(
            password, '0.0.0.0', port, role='control',
            coordinator=self.session_registry, identity=self.identity,
            windows_name=self.server_windows_name,
            machine_id=self.server_machine_id,
            configured_network_verifier=self._verify_configured_network_member,
            signing_key_loader=self._load_configured_signing_key,
            auth_guard=self.auth_guard,
        )
        self.data_network = NetworkServer(
            password, '0.0.0.0', port + 1, role='data',
            coordinator=self.session_registry, identity=self.identity,
            auth_guard=self.auth_guard,
        )
        self.file_network = FileLaneServer(
            host='0.0.0.0', port=port + 2, identity=self.identity,
            coordinator=self.session_registry,
            auth_guard=self.auth_guard,
        )
        self._cn_presence_engine = None
        self._cn_announce_stop = threading.Event()
        self._enable_cn_system_monitors = True
        self.lan_discovery = (
            LanDiscoveryResponder(
                port + 3,
                server_port=port,
                get_macs=local_macs,
                get_machine_id=lambda: self.server_machine_id,
                extra_packet_handler=self._handle_cn_discovery_packet,
                allow_legacy_discovery=self.allow_password_auth,
            )
            if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65532
            else None
        )
        self._local_browser_handoff_until = 0.0
        self.browser_wake_controller = BrowserWakeController()
        # The bridge is local-only and does not start a browser or retain URLs.
        self.browser_handoff_desktop = BrowserHandoffDesktop(
            start_bridge=False,
            on_capability=self._on_server_browser_capability,
            on_result=self._on_server_browser_result,
            on_disconnect=self._on_server_browser_disconnected,
        )
        self.cluster_browser_router = ClusterBrowserRouter(
            server_session_id=self.server_machine_id,
            endpoint_available=self._browser_endpoint_available,
            send=self._send_browser_control,
            now=time.monotonic,
            wake_destination=self._wake_browser_destination,
        )
        self.browser_move_observer = WinEventMoveObserver()
        self.browser_handoff_coordinator = BrowserHandoffCoordinator(
            desktop=self.browser_handoff_desktop,
            move_tracker=self.browser_move_observer.tracker,
            move_diagnostics=self.browser_move_observer.diagnostic_snapshot,
            to_physical=_browser_bounds_to_physical,
            send_candidate=self._stage_local_browser_candidate,
        )
        self.clipboard_hub = ClipboardHub(self.server_machine_id)
        self.cluster_file_router = ClusterFileRouter(
            self.server_machine_id,
            latest_offer=lambda: self.clipboard_hub.latest_item,
            endpoint_available=self._cluster_endpoint_available,
            send_control=self._send_cluster_file_control,
            send_file=self._send_cluster_file_frame,
        )
        self.cluster_file_lane = ServerClusterFileLane(
            self.server_machine_id,
            self.file_network,
            self.cluster_file_router,
        )
        self.transfer_controller = TransferController()
        if on_transfer_status:
            self.transfer_controller.subscribe(on_transfer_status)
        self.file_receiver = TransferReceiver(Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Conduit' / 'transfers' / 'server', controller=self.transfer_controller)
        self.file_receiver.attach(self.cluster_file_lane)
        self.transfer_cancellation = TransferCancellation(
            self.cluster_file_lane,
            self.transfer_controller,
            self.file_receiver,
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
        self.input_handler.register_callback(
            'return_to_server',
            self._return_cursor_to_server,
        )
        self._paste_route_lock = threading.RLock()
        self.global_hotkey_monitor = GlobalHotkeyMonitor(
            on_emergency_exit=self._request_app_shutdown,
            on_reload_connection=self._reload_connection,
            on_return_to_server=self._return_cursor_to_server,
        )
        
        self.control_connected = False
        self.data_connected = False
        self._running = False
        self._client_ready = False
        self._disconnecting = False
        self._disconnecting_sessions = set()
        self._ready_session_ids = set()
        self._clipboard_endpoint_ids = {}
        self._clipboard_sessions_by_endpoint = {}
        self._client_state_lock = threading.RLock()
        self._topology_ack_lock = threading.Lock()
        self._topology_ack_event = None
        self._topology_ack_version = None
        self._topology_commit_ack_event = None
        self._topology_commit_ack_version = None
        self._topology_transaction = None
        self._active_topology_session_ids = set()
        self._handoff_timeouts = {}
        self._role_swap_lock = threading.Lock()
        self._role_swap_transaction = None
        self._last_role_swap_available = None
        self._cn_enroll_lock = threading.Lock()
        self._cn_enroll_tx = None
        self.routing_suspended = False
        
        # Setup control network callbacks
        self.control_network.register_callback('connected', lambda d: self._on_socket_connected('control', d))
        self.control_network.register_callback('disconnected', lambda d: self._on_socket_disconnected('control', d))
        self.control_network.register_callback('switch_back', self.on_switch_back)
        self.control_network.register_callback('browser_handoff_edge', self.on_browser_handoff_edge)
        self.control_network.register_callback('switch_ack', self.on_switch_ack)
        self.control_network.register_callback(
            'browser_handoff_capabilities', self.on_browser_handoff_capabilities,
        )
        self.control_network.register_callback(
            'browser_handoff_capabilities_revoked', self.on_browser_handoff_capabilities_revoked,
        )
        self.control_network.register_callback(
            'browser_handoff_request', self.on_browser_handoff_request,
        )
        self.control_network.register_callback(
            'browser_handoff_candidate', self.on_browser_handoff_candidate,
        )
        self.control_network.register_callback(
            'browser_handoff_result', self.on_browser_handoff_result,
        )
        self.control_network.register_callback('topology_ack', self.on_topology_ack)
        self.control_network.register_callback(
            'topology_commit_ack',
            self.on_topology_commit_ack,
        )
        self.control_network.register_callback(
            'topology_rollback_ack',
            self.on_topology_rollback_ack,
        )
        self.control_network.register_callback(
            'clipboard_offer', self.on_remote_clipboard_offer
        )
        self.control_network.register_callback('file_manifest_request', self.on_file_manifest_request)
        self.control_network.register_callback('file_manifest_response', self.on_file_manifest_response)
        self.control_network.register_callback('file_manifest_failed', self.on_file_manifest_failed)
        self.control_network.register_callback('file_manifest_ack', self.on_file_manifest_ack)
        self.control_network.register_callback(
            'reload_connection_request',
            lambda data: self._reload_connection(),
        )
        self.control_network.register_callback(
            'role_swap_request', self.on_role_swap_request,
        )
        self.control_network.register_callback(
            'role_swap_accept', self.on_role_swap_accept,
        )
        self.control_network.register_callback(
            'role_swap_rejected', self.on_role_swap_rejected,
        )
        self.control_network.register_callback(
            'role_swap_commit_ack', self.on_role_swap_commit_ack,
        )
        self.control_network.register_callback(
            'configured_network_request', self.on_configured_network_request_message,
        )
        self.control_network.register_callback(
            'configured_network_enroll_offer', self.on_configured_network_enroll_offer,
        )
        self.control_network.register_callback(
            'configured_network_enroll_ack', self.on_configured_network_enroll_ack,
        )
        self.control_network.register_callback(
            'configured_network_rejected', self.on_configured_network_rejected,
        )
        self.control_network.register_callback(
            'candidate_pending',
            lambda _data: self._broadcast_role_swap_availability(),
        )
        
        # Setup data network callbacks
        self.data_network.register_callback('connected', lambda d: self._on_socket_connected('data', d))
        self.data_network.register_callback('disconnected', lambda d: self._on_socket_disconnected('data', d))
        self.data_network.register_callback('clipboard_sync', self.on_remote_copy)
        self.file_network.register_callback(
            'connected', lambda metadata, payload: self._on_socket_connected('file', metadata)
        )
        self.file_network.register_callback(
            'disconnected', lambda metadata, payload: self._on_socket_disconnected('file', metadata)
        )
        
        # Setup input callbacks
        self.input_handler.register_callback('edge_hit', self.on_edge_hit)
        self.input_handler.register_callback('browser_edge_hit', self.on_browser_edge_hit)
        self.input_handler.register_callback('mouse_move', self.on_mouse_move)
        self.input_handler.register_callback('mouse_click', self.on_mouse_click)
        self.input_handler.register_callback('mouse_scroll', self.on_mouse_scroll)
        self.input_handler.register_callback('key_press', self.on_key_press)
        self.input_handler.register_callback('key_release', self.on_key_release)

        # Setup clipboard
        self.clipboard = ClipboardHandler(
            on_clipboard_change=self.on_local_copy,
            on_clipboard_offer=self.on_local_clipboard_offer,
        )
        self.clipboard_hub.register_endpoint(
            self.server_machine_id,
            self._deliver_clipboard_to_server,
        )
        self.paste_coordinator = PasteCoordinator(self._request_remote_file_paste)
        self.paste_coordinator.before_paste = (
            self._refresh_active_destination_offer
        )
        self.hotkey_monitor = WindowsPasteHotkeyMonitor(self.paste_coordinator)
        self.clipboard_offer_state = ClipboardOfferState("server")
        self.file_paste_service = FilePasteService(
            _ServerClusterControl(self),
            self.file_receiver,
            self.file_publisher,
            TransferSender(
                self.cluster_file_lane,
                controller=self.transfer_controller,
            ),
            lambda hash_algorithm: snapshot_selection(self.clipboard.read_file_selection(),
                                                       hash_algorithm=hash_algorithm),
        )
        self.clipboard_sender = LatestWinsSender(self._send_clipboard_snapshot)
        self.pressed_keys = set()

    def cancel_transfer(self, job_id):
        return self.transfer_cancellation.request(job_id)

    def _get_paste_route_lock(self):
        lock = getattr(self, "_paste_route_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._paste_route_lock = lock
        return lock

    def set_screen_size(self, w, h):
        self.input_handler.set_screen_size(w, h)

    def start(self):
        c_success = self.control_network.start()
        d_success = self.data_network.start()
        f_success = self.file_network.start()
        if c_success and d_success and f_success:
            discovery = getattr(self, "lan_discovery", None)
            if discovery is not None:
                discovery.start()
            self.browser_handoff_desktop.start()
            try:
                self.browser_move_observer.start()
            except Exception as error:
                logger.warning("Browser move observer unavailable (%s)", type(error).__name__)
            self.global_hotkey_monitor.start()
            self._running = True
            self._cn_announce_stop.clear()
            self.announce_configured_networks(reason="server_start")
            if (
                self._enable_cn_system_monitors
                and os.name == "nt"
                and self._matching_server_configured_networks(include_connected=True)
            ):
                self._get_cn_presence_engine().start_system_monitors_only(
                    on_event=lambda ev: self.announce_configured_networks(reason=f"server_{ev}")
                )
            return True
        self.stop()
        return False

    def pause_lan_discovery(self):
        discovery = getattr(self, "lan_discovery", None)
        if discovery is not None:
            discovery.pause()

    def resume_lan_discovery(self):
        if not getattr(self, "_running", False):
            return False
        discovery = getattr(self, "lan_discovery", None)
        if discovery is not None:
            return discovery.resume()
        return False

    def stop(self):
        self._running = False
        announce_stop = self.__dict__.get("_cn_announce_stop")
        if announce_stop is not None:
            announce_stop.set()
        cn_engine = self.__dict__.get("_cn_presence_engine")
        if cn_engine is not None:
            try:
                cn_engine.stop()
            except Exception:
                pass
        discovery = getattr(self, "lan_discovery", None)
        if discovery is not None:
            discovery.stop()
        cancellation = getattr(self, 'transfer_cancellation', None)
        if cancellation is not None:
            cancellation.disconnect()
        observer = getattr(self, "browser_move_observer", None)
        if observer is not None:
            observer.stop()
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        self._abort_role_swap_transaction(shutdown=True)
        self._abort_cn_enrollment()
        self._abort_topology_transaction(shutdown=True)
        self.global_hotkey_monitor.stop()
        self.cluster_file_router.stop()
        self.cluster_browser_router.stop()
        self.browser_handoff_desktop.stop()
        self.session_registry.close()
        self.control_network.stop()
        self.data_network.stop()
        self.file_network.stop()
        self.input_handler.stop()
        self.clipboard.stop()
        self.clipboard_sender.stop()
        self.clipboard_hub.stop()
        self.hotkey_monitor.stop()
        self._notify_role_swap_availability(False)

    def _on_socket_connected(self, sock_type, data=None):
        session_id = (data or {}).get('session_id')
        if session_id is None:
            return False
        session = self.session_registry.get(session_id)
        if session is None:
            return False
        if sock_type == 'data' and session.data_lane is not None and session.file_lane is None:
            self._offer_file_lane(session_id)
        return self._refresh_session_readiness(session_id)

    def _refresh_session_readiness(self, session_id):
        session = self.session_registry.get(session_id)
        became_ready = False
        with self._client_state_lock:
            self.control_connected = bool(self.session_registry.active_sessions())
            self.data_connected = any(
                item.data_lane is not None
                for item in self.session_registry.active_sessions()
            )
            if (
                session is not None
                and session.ready
                and session_id not in self._ready_session_ids
            ):
                self._ready_session_ids.add(session_id)
                became_ready = True
            self._client_ready = bool(self.session_registry.ready_sessions())
        if became_ready:
            self.on_client_connected(session_id)
        self._broadcast_role_swap_availability()
        return became_ready

    def _on_socket_disconnected(self, sock_type, data=None):
        session_id = (data or {}).get('session_id')
        if session_id is None:
            return False
        with self._client_state_lock:
            if session_id in self._disconnecting_sessions:
                return False
            session = self.session_registry.get(session_id)
            if session is None:
                return False
            self._disconnecting_sessions.add(session_id)
            was_ready = session.ready or session_id in self._ready_session_ids
        try:
            self.file_network.revoke_session(session_id)
            self.session_registry.close(session_id)
            with self._client_state_lock:
                self._ready_session_ids.discard(session_id)
            if was_ready:
                self.on_client_disconnected(session_id)
            self._refresh_session_readiness(session_id)
            return True
        finally:
            with self._client_state_lock:
                self._disconnecting_sessions.discard(session_id)

    def on_client_connected(self, session_id=None):
        logger.info(
            "Client session %s connected on all lanes; waiting for topology Apply before input routing.",
            str(session_id)[:8] if session_id else "legacy",
        )
        message = {'type': 'display_inventory_request'}
        if session_id is None:
            self.control_network.send_message(message)
        else:
            self.control_network.send_message(message, session_id=session_id)
        if len(getattr(self, '_ready_session_ids', ())) <= 1:
            self.clipboard.start()
            self.hotkey_monitor.start()
        self._register_clipboard_endpoint(session_id)
        self.pressed_keys.clear()

    def activate_client_topology(self, topology):
        if not hasattr(topology, 'version') or not hasattr(topology, 'edge_mappings'):
            raise TypeError("active topology is required")
        self._install_topology(topology)
        message = self._topology_layout_message(topology, 'layout_config')
        if message is not None:
            self.control_network.send_message(message)

    def _install_topology(self, topology):
        previous_router = getattr(self, 'input_router', None)
        if previous_router is not None:
            previous_router.pause("topology changed", restore_center=False)
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        browser_router = getattr(self, "cluster_browser_router", None)
        if browser_router is not None:
            browser_router.topology_changed(topology.version)
        self.active_topology = topology
        self.input_handler.configure_topology_edges(topology, topology.server_id)
        self.input_router = InputRouter(
            topology,
            session_for_machine=self._session_for_machine,
            input_effects=_ServerInputEffects(self),
            handoff_failed=self._on_handoff_failed,
            ownership_changed=self._on_cursor_ownership_changed,
            accepted_edge=self._on_browser_handoff_accepted_edge,
            remote_viewport=getattr(self, 'remote_viewport', None),
        )
        if getattr(self, 'routing_suspended', False):
            self.input_router.pause("topology reset required")
            self.input_handler.stop()
        elif getattr(self, 'control_connected', True):
            self.input_handler.start_edge_detection()

    def set_remote_viewport(self, viewport):
        """Enable or disable Remote Mode viewport routing on a live Server."""
        if viewport is not None:
            if not isinstance(viewport, (tuple, list)) or len(viewport) != 2:
                raise ValueError("remote viewport must be a (width, height) pair")
            normalized = (int(viewport[0]), int(viewport[1]))
            if normalized[0] <= 0 or normalized[1] <= 0:
                raise ValueError("remote viewport dimensions must be positive")
        else:
            normalized = None
        if self._remote_destination_active():
            self._return_cursor_to_server()
        self.remote_viewport = normalized
        topology = getattr(self, 'active_topology', None)
        if topology is not None:
            self._install_topology(topology)
        return True

    def _session_for_machine(self, machine_id):
        authorized_session_ids = getattr(
            self,
            "_active_topology_session_ids",
            None,
        )
        return next(
            (
                session
                for session in self.session_registry.active_sessions()
                if session.ready
                and session.peer_identity == machine_id
                and (
                    authorized_session_ids is None
                    or session.session_id in authorized_session_ids
                )
            ),
            None,
        )

    def _browser_endpoint_available(self, session_id):
        if session_id == self.server_machine_id:
            return True
        session = self.session_registry.get(session_id)
        return bool(
            session is not None and session.ready and session.control_lane is not None
        )

    def _send_browser_control(self, session_id, message):
        if session_id == self.server_machine_id:
            if message.get("type") == "browser_handoff_result":
                return report_source_result(message)
            instance = message.get("browser_instance_id")
            request = message.get("request")
            if isinstance(instance, str) and isinstance(request, dict):
                self._local_browser_handoff_until = max(
                    getattr(self, "_local_browser_handoff_until", 0.0),
                    time.monotonic() + 3.0,
                )
            sent = bool(
                isinstance(instance, str)
                and isinstance(request, dict)
                and self.browser_handoff_desktop.submit_receiver_request(instance, request)
            )
            logger.info(
                "browser_handoff stage=destination_local_send type=%s instance=%s sent=%s",
                message.get("type"), instance, sent,
            )
            return sent
        try:
            sent = bool(self.control_network.send_message(message, session_id=session_id))
            logger.info(
                "browser_handoff stage=destination_remote_send type=%s session=%s sent=%s",
                message.get("type"), str(session_id)[:12], sent,
            )
            return sent
        except Exception as error:
            logger.info(
                "browser_handoff stage=destination_remote_send_exception type=%s session=%s reason=%s",
                message.get("type"), str(session_id)[:12], type(error).__name__,
            )
            return False

    def _wake_browser_destination(self, session_id):
        if session_id == self.server_machine_id:
            if self.browser_handoff_desktop.has_connections:
                remaining = self.browser_handoff_desktop.remaining_capability()
                if remaining is not None:
                    self.cluster_browser_router.register_capability(
                        self.server_machine_id,
                        self.server_machine_id,
                        remaining[1],
                        remaining[0],
                    )
                return True
            self._local_browser_handoff_until = max(
                getattr(self, "_local_browser_handoff_until", 0.0),
                time.monotonic() + 8.0,
            )
            activate = not self._remote_destination_active()
            launched = bool(self.browser_wake_controller.wake(activate=activate))
            logger.info(
                "browser_handoff stage=local_wake_browser launched=%s activate=%s",
                launched, activate,
            )
            return launched
        try:
            sent = bool(
                self.control_network.send_message(
                    {"type": "browser_handoff_wake"},
                    session_id=session_id,
                )
            )
        except Exception:
            sent = False
        logger.info(
            "browser_handoff stage=remote_wake_browser session=%s sent=%s",
            str(session_id)[:12], sent,
        )
        return sent

    def is_local_browser_handoff_opening(self):
        return (
            time.monotonic() < getattr(self, "_local_browser_handoff_until", 0.0)
            and foreground_window_is_chrome_or_self()
        )

    def _on_server_browser_disconnected(self, browser_instance_id, receiver_epoch):
        remaining = self.browser_handoff_desktop.remaining_capability()
        if remaining is not None:
            return self.cluster_browser_router.register_capability(
                self.server_machine_id,
                self.server_machine_id,
                remaining[1],
                remaining[0],
            )
        return self.cluster_browser_router.revoke_capability(
            self.server_machine_id,
            browser_instance_id=browser_instance_id,
            receiver_epoch=receiver_epoch,
        )

    def on_browser_handoff_capabilities_revoked(self, data):
        if not isinstance(data, dict):
            return False
        revoked = self.cluster_browser_router.revoke_capability(
            data.get("session_id"),
            browser_instance_id=data.get("browser_instance_id"),
            receiver_epoch=data.get("receiver_epoch"),
        )
        logger.info(
            "browser_handoff stage=capability_revoked_received instance=%s revoked=%s",
            data.get("browser_instance_id"), revoked,
        )
        return revoked

    def on_browser_handoff_capabilities(self, data):
        if not isinstance(data, dict):
            return False
        accepted = self.cluster_browser_router.register_capability(
            data.get("session_id"),
            data.get("peer_identity"),
            data.get("receiver_epoch"),
            data.get("browser_instance_id"),
        )
        logger.info(
            "browser_handoff stage=capability_received instance=%s accepted=%s",
            data.get("browser_instance_id"), accepted,
        )
        return accepted

    def on_browser_handoff_request(self, data):
        if not isinstance(data, dict):
            return False
        accepted = self.cluster_browser_router.accept_request(data.get("session_id"), data)
        request = data.get("request")
        logger.info(
            "browser_handoff stage=request_received request=%s accepted=%s",
            request.get("request_id") if isinstance(request, dict) else None,
            accepted,
        )
        return accepted

    def on_browser_handoff_candidate(self, data):
        if not isinstance(data, dict):
            return False
        accepted = self.cluster_browser_router.stage_candidate(
            data.get("session_id"), data.get("peer_identity"), data.get("candidate"),
        )
        candidate = data.get("candidate") or {}
        logger.info(
            "browser_handoff stage=candidate_received gesture=%s accepted=%s",
            candidate.get("gesture_id"), accepted,
        )
        return accepted

    def _on_browser_handoff_accepted_edge(self, event):
        if not isinstance(event, dict) or not event.get("gesture_id"):
            return False
        source_session_id = event.get("source_session_id") or self.server_machine_id
        destination_session_id = event.get("destination_session_id") or self.server_machine_id
        ticket = self.cluster_browser_router.authorize_edge(
            source_session_id,
            event.get("source_machine_id"),
            destination_session_id,
            event.get("destination_machine_id"),
            event.get("topology_version"),
            gesture_id=event.get("gesture_id"),
            source_display_id=event.get("source_display_id"),
            source_side=event.get("source_side"),
        )
        accepted = ticket is not None
        logger.info(
            "browser_handoff stage=edge_authorized gesture=%s accepted=%s",
            event.get("gesture_id"), accepted,
        )
        return accepted

    def on_browser_handoff_result(self, data):
        if not isinstance(data, dict) or data.get("type") != "browser_handoff_result":
            return False
        # Transport fields are supplied by the authenticated NetworkServer;
        # keep them out of the strict browser result payload validator.
        payload = {key: value for key, value in data.items()
                   if key not in {"type", "session_id", "peer_identity", "addr"}}
        accepted = self.cluster_browser_router.accept_result(data.get("session_id"), payload)
        logger.info(
            "browser_handoff stage=result_received request=%s accepted=%s",
            data.get("request_id"), accepted,
        )
        return accepted

    def _on_server_browser_capability(self, browser_instance_id, receiver_epoch):
        return self.cluster_browser_router.register_capability(
            self.server_machine_id,
            self.server_machine_id,
            receiver_epoch,
            browser_instance_id,
        )

    def _on_server_browser_result(self, _browser_instance_id, message):
        if not isinstance(message, dict) or message.get("type") != "browser_handoff_result":
            return False
        return self.cluster_browser_router.accept_result(
            self.server_machine_id, {key: value for key, value in message.items() if key != "type"},
        )

    def _stage_local_browser_candidate(self, candidate):
        accepted = self.cluster_browser_router.stage_candidate(
            self.server_machine_id,
            self.server_machine_id,
            candidate,
        )
        logger.info(
            "browser_handoff stage=local_candidate_staged gesture=%s accepted=%s",
            candidate.get("gesture_id"), accepted,
        )
        return accepted

    def _restore_topology(self, topology):
        if topology is not None:
            self._install_topology(topology)
            return
        self.active_topology = None
        self.input_router = None
        self.input_handler.stop()
        self.input_handler.clear_topology_edges()

    def _topology_layout_message(self, topology, message_type, machine_id=None):
        if machine_id is None:
            mappings = tuple(
                mapping
                for mapping in topology.edge_mappings
                if mapping.source_machine_id == topology.server_id
                and mapping.destination_machine_id != topology.server_id
            )
        else:
            mappings = tuple(
                mapping
                for mapping in topology.edge_mappings
                if mapping.destination_machine_id == machine_id
            )
        if not mappings:
            return None
        machines = {
            placed.group.machine_id: placed.group
            for placed in topology.machines
        }
        mapping = mappings[0]
        source_display = machines[mapping.source_machine_id].display(
            mapping.source_display_id
        )
        client_display = machines[mapping.destination_machine_id].display(
            mapping.destination_display_id
        )
        return {
            'type': message_type,
            'topology_version': topology.version,
            'position': mapping.source_side,
            'server_width': self.input_handler.screen_width,
            'server_height': self.input_handler.screen_height,
            'server_display_id': mapping.source_display_id,
            'server_rect': [
                source_display.rect.left,
                source_display.rect.top,
                source_display.rect.right,
                source_display.rect.bottom,
            ],
            'client_display_id': mapping.destination_display_id,
            'client_rect': [
                client_display.rect.left,
                client_display.rect.top,
                client_display.rect.right,
                client_display.rect.bottom,
            ],
            'client_edge': mapping.destination_side,
        }

    def apply_topology_candidate(
        self,
        topology,
        on_persist,
        on_complete,
        timeout=3.0,
        center_cursor=None,
    ):
        with self._topology_ack_lock:
            if getattr(self, "_topology_transaction", None) is not None:
                return False
        previous = getattr(self, 'active_topology', None)
        suspended_before = getattr(self, 'routing_suspended', False)
        previous_session_ids = set(
            getattr(self, "_active_topology_session_ids", ())
        )
        clipboard_hub = getattr(self, 'clipboard_hub', None)
        self._release_forwarded_keys()
        release = (
            getattr(self.input_handler, 'release_all_injected_input', None)
            or self.input_handler.release_all_injected_keys
        )
        release()
        self.input_handler.stop()
        if self.on_capture_stop:
            self.on_capture_stop()
        if center_cursor is None:
            router = getattr(self, 'input_router', None)
            should_center = (
                router is not None
                and getattr(router, 'active_session_id', None) is not None
            ) if router is not None else True
        else:
            should_center = bool(center_cursor)

        if should_center:
            server_group = next(
                placed.group
                for placed in topology.machines
                if placed.group.machine_id == topology.server_id
            )
            primary = next(
                display
                for display in server_group.displays
                if display.enabled and display.primary
            )
            self.input_handler.inject_position(
                (primary.rect.left + primary.rect.right) // 2,
                (primary.rect.top + primary.rect.bottom) // 2,
            )
        if clipboard_hub is not None:
            clipboard_hub.pause_delivery()
        file_router = getattr(self, "cluster_file_router", None)
        if file_router is not None:
            file_router.pause()
        candidate_machine_ids = {
            placed.group.machine_id for placed in topology.machines
        }
        candidate_client_ids = candidate_machine_ids - {topology.server_id}
        registry = getattr(self, "session_registry", None)
        sessions = tuple(
            () if registry is None else registry.ready_sessions()
        )
        participants = {
            session.session_id: session.peer_identity for session in sessions
        }
        legacy_message = None
        if registry is None:
            legacy_message = self._topology_layout_message(
                topology, 'topology_apply'
            )
            if legacy_message is not None:
                participants = {"legacy": "legacy"}
        condition = threading.Condition(self._topology_ack_lock)
        transaction = {
            "version": topology.version,
            "participants": frozenset(participants),
            "prepare": set(),
            "commit": set(),
            "rollback": set(),
            "disconnected": set(),
            "failed": (
                registry is not None
                and {session.peer_identity for session in sessions}
                != candidate_client_ids
            ),
            "shutdown": False,
            "condition": condition,
        }
        with self._topology_ack_lock:
            self._topology_transaction = transaction

        sent_participants = set()
        for session_id, machine_id in participants.items():
            message = (
                legacy_message
                if session_id == "legacy"
                else self._topology_layout_message(
                    topology,
                    'topology_apply',
                    machine_id,
                )
            )
            if message is None:
                transaction["failed"] = True
                continue
            message = dict(message)
            message['version'] = topology.version
            sent = (
                self.control_network.send_message(message)
                if session_id == "legacy"
                else self.control_network.send_message(
                    message,
                    session_id=session_id,
                )
            )
            if sent:
                sent_participants.add(session_id)
            else:
                transaction["failed"] = True

        def finish():
            expected = transaction["participants"]
            with condition:
                prepared = condition.wait_for(
                    lambda: transaction["failed"]
                    or transaction["prepare"] == expected,
                    timeout,
                ) and not transaction["failed"]
            committed = bool(prepared)
            if committed:
                for session_id in expected:
                    message = {'type': 'topology_commit', 'version': topology.version}
                    sent = (
                        self.control_network.send_message(message)
                        if session_id == "legacy"
                        else self.control_network.send_message(
                            message, session_id=session_id
                        )
                    )
                    if not sent:
                        committed = False
                if committed:
                    with condition:
                        committed = condition.wait_for(
                            lambda: transaction["failed"]
                            or transaction["commit"] == expected,
                            timeout,
                        ) and not transaction["failed"]
            with condition:
                if transaction["failed"]:
                    committed = False
            persisted = False
            candidate_persisted = False
            if committed:
                try:
                    persisted = bool(on_persist(topology))
                    candidate_persisted = persisted
                except Exception as error:
                    logger.error(
                        "Could not persist acknowledged topology (%s)",
                        error_name(error),
                    )
                with condition:
                    if registry is not None:
                        ready_session_ids = {
                            session.session_id
                            for session in registry.ready_sessions()
                        }
                        if ready_session_ids != expected:
                            transaction["failed"] = True
                    if transaction["failed"]:
                        persisted = False
                if persisted:
                    try:
                        self._active_topology_session_ids = {
                            session_id
                            for session_id in expected
                            if session_id != "legacy"
                        }
                        self.routing_suspended = False
                        self._install_topology(topology)
                    except Exception as error:
                        logger.error(
                            "Could not install acknowledged topology (%s)",
                            error_name(error),
                        )
                        persisted = False
                        self.routing_suspended = suspended_before
                        self._active_topology_session_ids = previous_session_ids
            if not persisted and candidate_persisted:
                try:
                    if not bool(on_persist(previous)):
                        logger.error(
                            "Could not restore previous persisted topology"
                        )
                except Exception as error:
                    logger.error(
                        "Could not restore previous persisted topology (%s)",
                        error_name(error),
                    )
            shutdown = transaction["shutdown"]
            if not persisted and not shutdown:
                for session_id in sent_participants:
                    message = {'type': 'topology_rollback', 'version': topology.version}
                    if session_id == "legacy":
                        self.control_network.send_message(message)
                    else:
                        self.control_network.send_message(
                            message, session_id=session_id
                        )
                with condition:
                    condition.wait_for(
                        lambda: transaction["rollback"] >= sent_participants,
                        timeout,
                    )
                    inconsistent = sent_participants - transaction["rollback"]
                for session_id in inconsistent:
                    if session_id != "legacy":
                        self.control_network.disconnect(session_id=session_id)
                self._active_topology_session_ids = (
                    previous_session_ids
                    - inconsistent
                    - transaction["disconnected"]
                )
                self._restore_topology(previous)
            elif persisted:
                for session_id in expected:
                    message = {'type': 'topology_finalize', 'version': topology.version}
                    if session_id == "legacy":
                        self.control_network.send_message(message)
                    else:
                        self.control_network.send_message(
                            message, session_id=session_id
                        )
            if not shutdown:
                if file_router is not None:
                    file_router.resume()
                if clipboard_hub is not None:
                    clipboard_hub.resume_delivery()
            with self._topology_ack_lock:
                if self._topology_transaction is transaction:
                    self._topology_transaction = None
            if not shutdown:
                self._broadcast_role_swap_availability()
            on_complete(persisted)

        if participants:
            threading.Thread(target=finish, daemon=True).start()
        else:
            finish()
        return True

    def on_topology_ack(self, data):
        return self._record_topology_ack("prepare", data)

    def on_topology_commit_ack(self, data):
        return self._record_topology_ack("commit", data)

    def on_topology_rollback_ack(self, data):
        return self._record_topology_ack("rollback", data)

    def _record_topology_ack(self, phase, data):
        with self._topology_ack_lock:
            transaction = getattr(self, "_topology_transaction", None)
            if transaction is None or data.get("version") != transaction["version"]:
                return False
            session_id = data.get("session_id") or "legacy"
            if session_id not in transaction["participants"]:
                return False
            transaction[phase].add(session_id)
            transaction["condition"].notify_all()
            return True

    def _abort_topology_transaction(self, session_id=None, shutdown=False):
        lock = getattr(self, "_topology_ack_lock", None)
        if lock is None:
            return False
        with lock:
            transaction = getattr(self, "_topology_transaction", None)
            if transaction is None:
                return False
            if (
                session_id is not None
                and session_id not in transaction["participants"]
            ):
                return False
            if session_id is not None:
                transaction["disconnected"].add(session_id)
            transaction["failed"] = True
            transaction["shutdown"] = bool(
                transaction["shutdown"] or shutdown
            )
            transaction["condition"].notify_all()
            return True

    def _offer_file_lane(self, session_id):
        session = self.session_registry.get(session_id)
        if session is None or session.data_lane is None:
            raise RuntimeError("file lane cannot be offered before session binding")
        self.file_network.offer_session(None, session_id)
        return self.control_network.send_message(
            {
                'type': 'file_lane_offer',
                'port': self.file_network.port,
                'session_id': session_id,
            },
            session_id=session_id,
        )

    def on_client_disconnected(self, session_id=None):
        logger.info("Client session %s disconnected.", str(session_id)[:8] if session_id else "legacy")
        self._abort_role_swap_transaction(session_id=session_id)
        self._abort_topology_transaction(session_id=session_id)
        if session_id is not None:
            getattr(self, "_active_topology_session_ids", set()).discard(
                session_id
            )
            timeouts = self.__dict__.get("_handoff_timeouts")
            if timeouts is not None:
                timeouts.pop(session_id, None)
        endpoint_ids = getattr(self, '_clipboard_endpoint_ids', {})
        endpoint_id = endpoint_ids.pop(session_id, None)
        sessions_by_endpoint = getattr(
            self,
            '_clipboard_sessions_by_endpoint',
            {},
        )
        current_session_id = sessions_by_endpoint.get(endpoint_id)
        cluster_file_router = getattr(self, 'cluster_file_router', None)
        if cluster_file_router is not None and endpoint_id is not None:
            cluster_file_router.endpoint_disconnected(endpoint_id)
        cluster_browser_router = getattr(self, 'cluster_browser_router', None)
        if cluster_browser_router is not None and session_id is not None:
            cluster_browser_router.endpoint_disconnected(session_id)
        clipboard_hub = getattr(self, 'clipboard_hub', None)
        if current_session_id == session_id:
            sessions_by_endpoint.pop(endpoint_id, None)
        if (
            clipboard_hub is not None
            and endpoint_id is not None
            and current_session_id == session_id
        ):
            clipboard_hub.disconnect_endpoint(endpoint_id)
        self.suspend_input_routing("client disconnected")
        if session_id is not None and self.session_registry.ready_sessions():
            self._broadcast_role_swap_availability()
            return
        logger.info("No ready Clients remain; stopping edge detection and wiping clipboard.")
        self.pressed_keys.clear()
        if self.on_capture_stop:
            self.on_capture_stop()
        self.input_handler.stop()
        self.clipboard.stop()
        if clipboard_hub is not None:
            clipboard_hub.clear_state()
        if session_id is None:
            self.file_network.close()
        self.paste_coordinator.reset()
        self.hotkey_monitor.stop()
        self._broadcast_role_swap_availability()

    def suspend_input_routing(self, reason="topology reset required"):
        """Idempotently stop cluster input while leaving other ready lanes alive."""
        was_suspended = getattr(self, 'routing_suspended', False)
        self.routing_suspended = True
        router = getattr(self, 'input_router', None)
        if router is not None:
            request_pause = getattr(router, "request_pause", None)
            if request_pause is not None:
                request_pause(reason)
        self.input_handler.stop()
        if router is not None:
            _display_id, center = router.topology.server_primary_center()
        else:
            center = (
                getattr(self.input_handler, "screen_width", 1920) // 2,
                getattr(self.input_handler, "screen_height", 1080) // 2,
            )
        _ServerInputEffects(self).restore_paused(center)

        def notify_survivors():
            registry = getattr(self, 'session_registry', None)
            sessions = () if registry is None else tuple(registry.ready_sessions())
            network = getattr(self, 'control_network', None)
            if network is None:
                return
            message = {'type': 'topology_suspend', 'reason': 'client_disconnected'}
            if registry is None:
                network.send_message(message)
            else:
                for session in sessions:
                    network.send_message(message, session_id=session.session_id)

        notify_survivors()
        if router is not None:
            def finish_router_pause():
                try:
                    router.pause(reason)
                except Exception as exc:
                    logger.error(
                        "[cursor] Failed to finish router suspension (%s)",
                        type(exc).__name__,
                    )
                finally:
                    if getattr(self, "routing_suspended", False):
                        self.input_handler.stop()
                        notify_survivors()

            threading.Thread(
                target=finish_router_pause,
                name="input-routing-suspend",
                daemon=True,
            ).start()
        self.pressed_keys.clear()
        return not was_suspended

    def _on_handoff_failed(self, session_id, reason):
        lock = self.__dict__.setdefault("_handoff_timeout_lock", threading.Lock())
        with lock:
            timeouts = self.__dict__.setdefault("_handoff_timeouts", {})
            if reason == "handoff timeout":
                count = timeouts.get(session_id, 0) + 1
                timeouts[session_id] = count
                if count < 4:
                    logger.warning(
                        "[cursor] Handoff timed out for session=%s (%d/4); "
                        "returned cursor to Server without disconnecting",
                        str(session_id)[:8],
                        count,
                    )
                    apply_route = getattr(self, "_apply_clipboard_offer_route", None)
                    if callable(apply_route):
                        apply_route()
                    return
            timeouts.pop(session_id, None)
        logger.warning(
            "[cursor] Handoff failed for session=%s reason=%s; suspending routing",
            str(session_id)[:8],
            reason,
        )
        self.suspend_input_routing("cursor handoff failed")

        def close_failed_session():
            try:
                self.control_network.disconnect(session_id=session_id)
            except Exception as exc:
                logger.error(
                    "[cursor] Failed to close handoff session (%s)",
                    type(exc).__name__,
                )

        threading.Thread(
            target=close_failed_session,
            name=f"cursor-handoff-close-{str(session_id)[:8]}",
            daemon=True,
        ).start()

    def _on_cursor_ownership_changed(self, _state):
        self._apply_clipboard_offer_route()

    def on_browser_handoff_edge(self, data):
        router = getattr(self, 'input_router', None)
        if (getattr(self, 'routing_suspended', False) or router is None
                or type(data) is not dict or data.get('type') != 'browser_handoff_edge'):
            return False
        return router.authorize_browser_edge(
            data.get('peer_identity'), data.get('source_display_id'), data.get('source_side'),
            data.get('ratio'), session_id=data.get('session_id'),
            topology_version=data.get('topology_version'), gesture_id=data.get('gesture_id'))

    def on_browser_edge_hit(self, direction, ratio, region=None):
        router = getattr(self, 'input_router', None)
        coordinator = getattr(self, 'browser_handoff_coordinator', None)
        desktop = getattr(coordinator, 'desktop', None)
        if (getattr(self, 'routing_suspended', False) or router is None or region is None
                or coordinator is None
                or (desktop is not None and hasattr(desktop, "has_connections") and not desktop.has_connections)
                or not coordinator.move_tracker.has_active_move()):
            return False
        has_unclaimed = getattr(coordinator.move_tracker, 'has_unclaimed_active_move', None)
        if callable(has_unclaimed) and not has_unclaimed(browser_only=True):
            return True
        from app.browser_handoff.edge_band import configured_edge_region
        gesture = coordinator.claim_edge(
            display_rect=region.source_rect,
            edge_region=configured_edge_region(region.source_rect, direction),
            source_display_id=region.source_display_id, source_side=direction,
            topology_version=router.topology.version, capture_active=True)
        if gesture is not None:
            router.authorize_browser_edge(
                region.source_machine_id, region.source_display_id,
                direction, ratio, topology_version=router.topology.version, gesture_id=gesture,
            )
        return True

    def on_edge_hit(self, direction, ratio, region=None):
        if getattr(self, "routing_suspended", False):
            return False
        with self._get_paste_route_lock():
            if getattr(self, "routing_suspended", False):
                return False
            paste_service = getattr(self, "file_paste_service", None)
            if (
                paste_service is not None
                and paste_service.destination_paste_active
            ):
                logger.info(
                    "Ignoring screen edge while the local paste destination is active."
                )
                return False
            router = getattr(self, 'input_router', None)
            if router is None or region is None:
                return False
            cancel_edit = getattr(self, 'on_topology_edit_cancel', None)
            if cancel_edit is not None:
                cancel_edit()
            browser_gesture_id = None
            coordinator = getattr(self, "browser_handoff_coordinator", None)
            if coordinator is not None:
                try:
                    from app.browser_handoff.edge_band import configured_edge_region
                    browser_gesture_id = coordinator.claim_edge(
                        display_rect=region.source_rect,
                        edge_region=configured_edge_region(
                            region.source_rect,
                            region.source_side,
                        ),
                        source_display_id=region.source_display_id,
                        source_side=region.source_side,
                        topology_version=router.topology.version,
                    )
                except Exception as error:
                    logger.info(
                        "browser_handoff stage=server_edge_claim_exception reason=%s",
                        type(error).__name__,
                    )
                    browser_gesture_id = None
            logger.info(
                "browser_handoff stage=server_edge_claimed gesture=%s display=%s side=%s",
                browser_gesture_id, region.source_display_id, region.source_side,
            )
            edge_kwargs = {"topology_version": router.topology.version}
            if browser_gesture_id is not None:
                edge_kwargs["gesture_id"] = browser_gesture_id
            switched = router.handle_edge(
                region.source_machine_id,
                region.source_display_id,
                region.source_side,
                ratio,
                **edge_kwargs,
            )
            logger.info(
                "browser_handoff stage=server_edge_routed gesture=%s switched=%s",
                browser_gesture_id, switched,
            )
            return switched

    def on_switch_ack(self, data):
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is None:
            return False
        acked = router.acknowledge_handoff(
            handoff_id=data.get('handoff_id'),
            session_id=data.get('session_id'),
            machine_id=data.get('peer_identity'),
            topology_version=data.get('topology_version'),
        )
        if acked and data.get('session_id') is not None:
            lock = self.__dict__.get("_handoff_timeout_lock")
            timeouts = self.__dict__.get("_handoff_timeouts")
            if timeouts is not None:
                if lock is not None:
                    with lock:
                        timeouts.pop(data.get('session_id'), None)
                else:
                    timeouts.pop(data.get('session_id'), None)
        return acked

    def on_switch_back(self, data):
        if getattr(self, "routing_suspended", False):
            return False
        with self._get_paste_route_lock():
            return self._on_switch_back_locked(data)

    def _on_switch_back_locked(self, data):
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is None:
            return False
        logger.info(
            "[cursor] Switch-back received machine=%r session=%s "
            "display=%r side=%r ratio=%r topology=%r",
            data.get('peer_identity'),
            str(data.get('session_id'))[:8],
            data.get('source_display_id'),
            data.get('source_side'),
            data.get('ratio'),
            data.get('topology_version'),
        )
        edge_kwargs = {
            "session_id": data.get('session_id'),
            "topology_version": data.get('topology_version'),
        }
        if data.get('gesture_id') is not None:
            edge_kwargs["gesture_id"] = data.get('gesture_id')
        switched = router.handle_edge(
            data.get('peer_identity'),
            data.get('source_display_id'),
            data.get('source_side'),
            data.get('ratio', 0.5),
            **edge_kwargs,
        )
        if switched:
            session_id = data.get('session_id')
            timeouts = self.__dict__.get("_handoff_timeouts")
            if timeouts is not None and session_id is not None:
                lock = self.__dict__.get("_handoff_timeout_lock")
                if lock is not None:
                    with lock:
                        timeouts.pop(session_id, None)
                else:
                    timeouts.pop(session_id, None)
        router_state = getattr(router, "state", None)
        if switched and (
            router_state is None or isinstance(router_state, LocalServer)
        ):
            self._apply_clipboard_offer_route()
            logger.info("[cursor] Switch-back accepted; Server owns the cursor")
        elif switched:
            logger.info("[cursor] Client-to-Client handoff is awaiting acknowledgement")
        else:
            logger.warning("[cursor] Switch-back rejected; router state unchanged")
        return switched

    def on_mouse_move(self, dx, dy):
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is not None:
            return router.forward_mouse_move(dx, dy)
        self.control_network.send_message({
            'type': 'mouse_move',
            'dx': dx,
            'dy': dy
        })

    def on_mouse_position(self, x, y):
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is not None:
            return router.forward_mouse_position(x, y)
        self.control_network.send_message({
            'type': 'mouse_position',
            'x': x,
            'y': y
        })

    def on_mouse_click(self, button, pressed):
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is not None:
            return router.forward_button(button, pressed)
        self.control_network.send_message({
            'type': 'mouse_click',
            'button': button,
            'pressed': pressed
        })

    def on_mouse_scroll(self, dx, dy):
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is not None:
            return router.forward_scroll(dx, dy)
        self.control_network.send_message({
            'type': 'mouse_scroll',
            'dx': dx,
            'dy': dy
        })

    def on_key_press(self, key_data):
        val = key_data.get('value')
        if val:
            self.pressed_keys.add(val)
            if self.paste_coordinator.on_key_press(val):
                return

        # Check emergency exit (Ctrl+Alt+Shift+Escape) & Reload Connection (Ctrl+Alt+Shift+R)
        has_ctrl = any(k in self.pressed_keys for k in ('ctrl', 'ctrl_l', 'ctrl_r'))
        has_alt = any(k in self.pressed_keys for k in ('alt', 'alt_l', 'alt_r', 'alt_gr'))
        has_shift = any(k in self.pressed_keys for k in ('shift', 'shift_l', 'shift_r'))
        has_esc = val in ('esc', 'escape')
        has_r = val in ('r', 'R')
        
        if has_ctrl and has_alt and has_shift and has_esc:
            self._request_app_shutdown()
            return

        if has_ctrl and has_alt and has_shift and has_r:
            logger.warning("RELOAD CONNECTION TRIGGERED (Ctrl+Shift+Alt+R)! Soft-resetting active connection and restoring local control.")
            self._release_forwarded_keys()
            self._reload_connection()
            return

        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is not None:
            return router.forward_key_press(key_data)
        self.control_network.send_message({
            'type': 'key_press',
            'key': key_data
        })

    def on_key_release(self, key_data):
        val = key_data.get('value')
        if val and self.paste_coordinator.on_key_release(val):
            self.pressed_keys.discard(val)
            return
        if val in self.pressed_keys:
            self.pressed_keys.discard(val)
        if getattr(self, "routing_suspended", False):
            return False
        router = getattr(self, 'input_router', None)
        if router is not None:
            return router.forward_key_release(key_data)
        self.control_network.send_message({
            'type': 'key_release',
            'key': key_data
        })

    def _release_forwarded_keys(self):
        router = getattr(self, 'input_router', None)
        if router is not None:
            router.pause("input release")
            self.pressed_keys.clear()
            return
        payloads = [
            {'type': 'special', 'value': key}
            for key in sorted(self.pressed_keys - {'esc', 'escape'})
        ]
        for key_data in payloads:
            self.control_network.send_message({
                'type': 'key_release',
                'key': key_data,
            })
        self.pressed_keys.clear()

    def set_screen_size(self, w, h):
        self._screen_width = w
        self._screen_height = h
        self.input_handler.set_screen_size(w, h)

    def _on_emergency_exit(self):
        with self._get_paste_route_lock():
            return self._emergency_exit_locked()

    def _request_app_shutdown(self):
        self.prepare_app_shutdown()
        callback = getattr(self, "on_app_shutdown", None)
        if callback is not None:
            callback()
            return
        self._on_emergency_exit()

    def _return_cursor_to_server(self):
        router = getattr(self, "input_router", None)
        if router is not None:
            return bool(router.return_to_server_primary("shortcut"))

        input_handler = self.input_handler
        release = getattr(input_handler, "release_all_injected_input", None)
        if release is not None:
            release()
        effects = _ServerInputEffects(self)
        effects.release_local_input()
        center = (
            getattr(input_handler, "screen_width", 1920) // 2,
            getattr(input_handler, "screen_height", 1080) // 2,
        )
        effects.restore_paused(center)
        logger.info("[cursor] Returned to Server primary (shortcut fallback)")
        return True

    def prepare_app_shutdown(self):
        self._release_forwarded_keys()

    def _emergency_exit_locked(self):
        router = getattr(self, 'input_router', None)
        mouse_loc = (
            "REMOTE CLIENT SCREEN"
            if router is not None and router.active_session_id is not None
            else "LOCAL HOST SCREEN"
        )
        logger.warning("[HOTKEY DIAGNOSTIC] Ctrl+Alt+Shift+Escape triggered on Server! Cursor location: %s. Forcefully disconnecting client and returning control.", mouse_loc)
        self._release_forwarded_keys()
        self.pressed_keys.clear()
        if getattr(self, 'on_capture_stop', None):
            try:
                self.on_capture_stop()
            except Exception as error:
                logger.debug("Error calling on_capture_stop: %s", error_name(error))
        lock = getattr(self, "_client_state_lock", None)
        if lock:
            with lock:
                self._client_ready = False
                self.control_connected = False
                self.data_connected = False
        else:
            self._client_ready = False
            self.control_connected = False
            self.data_connected = False
        if hasattr(self, 'input_handler') and self.input_handler:
            try:
                self.input_handler.stop()
            except Exception:
                pass
        if getattr(self, 'control_network', None):
            try:
                self.control_network.disconnect()
            except Exception:
                pass
        if getattr(self, 'data_network', None):
            try:
                self.data_network.disconnect()
            except Exception:
                pass
        if getattr(self, 'session_registry', None):
            try:
                self.session_registry.close()
            except Exception:
                pass
        if getattr(self, 'file_network', None):
            try:
                self.file_network.revoke_session()
            except Exception:
                pass

    def _reload_connection(self):
        callback = getattr(self, 'on_reload_started', None)
        if callback is not None:
            callback()
        router = getattr(self, 'input_router', None)
        mouse_loc = (
            "REMOTE CLIENT SCREEN"
            if router is not None and router.active_session_id is not None
            else "LOCAL HOST SCREEN"
        )
        logger.warning("[HOTKEY DIAGNOSTIC] Ctrl+Alt+Shift+R triggered on Server! Cursor location: %s. Soft-resetting active connection and restoring local control.", mouse_loc)
        return self.broadcast_cluster_command(
            "reload_connection",
            local_cleanup=lambda _command: self._on_emergency_exit(),
        )

    def broadcast_cluster_command(
        self,
        command_type,
        payload=None,
        local_cleanup=None,
    ):
        registry = getattr(self, "session_registry", None)
        if registry is None:
            self.prepare_app_shutdown()
            message = dict(payload or {})
            message["type"] = command_type
            sent = self.control_network.send_message(message)
            if local_cleanup is not None:
                local_cleanup(message)
            return sent
        def finish(command):
            if local_cleanup is not None:
                local_cleanup(command)
            elif command_type == "set_daemon_mode":
                router = getattr(self, "input_router", None)
                if router is not None and not getattr(
                    self, "routing_suspended", False
                ):
                    router.resume()

        broadcaster = ClusterCommandBroadcaster(
            ready_sessions=registry.ready_sessions,
            send=lambda session_id, message: self.control_network.send_message(
                message,
                session_id=session_id,
            ),
            release_input=self.prepare_app_shutdown,
            local_cleanup=finish,
        )
        return broadcaster.broadcast(command_type, payload)

    def on_local_copy(self, snapshot):
        work = {"snapshot": snapshot}
        pending_sequence = getattr(
            self,
            "_pending_local_ordinary_sequence",
            None,
        )
        if pending_sequence is not None:
            work["source_sequence"] = pending_sequence
            self._pending_local_ordinary_sequence = None
        state = getattr(self, "clipboard_offer_state", None)
        if (
            not hasattr(self, "session_registry")
            and state is not None
            and state.current_offer is not None
            and state.current_offer.source == "server"
            and state.current_offer.kind == "ordinary"
        ):
            work["offer"] = state.current_offer
        queued = self.clipboard_sender.submit(work)
        logger.info(
            "Clipboard snapshot queued (role=server formats=%s bytes=%d queued=%s)",
            ",".join(entry.kind for entry in snapshot.entries),
            sum(len(entry.data) for entry in snapshot.entries),
            queued,
        )
        return queued

    def _send_clipboard_snapshot(self, work):
        snapshot = work["snapshot"]
        offer = work.get("offer")
        source_sequence = work.get("source_sequence")
        if source_sequence is None and offer is not None:
            source_sequence = offer.sequence
        if source_sequence is None:
            source_sequence = self._next_local_clipboard_sequence()
        with self._get_paste_route_lock():
            item = self._get_clipboard_hub().accept_ordinary(
                self.server_machine_id,
                source_sequence,
                snapshot,
            )
            sent = item is not None
            if item is not None:
                state = self._get_clipboard_offer_state()
                state.accept_cluster(
                    item.revision,
                    "server",
                    item.kind,
                    item.source_sequence,
                    session_id="cluster",
                )
                self._apply_clipboard_offer_route()
        logger.info(
            "Clipboard snapshot accepted (role=server formats=%s bytes=%d accepted=%s)",
            ",".join(entry.kind for entry in snapshot.entries),
            sum(len(entry.data) for entry in snapshot.entries),
            sent,
        )
        return sent

    def on_remote_copy(self, data):
        if not isinstance(data, dict):
            return False
        session_id = data.get("session_id")
        peer_identity = data.get("peer_identity")
        session = self.session_registry.get(session_id)
        if (
            session is None
            or not session.ready
            or session.peer_identity != peer_identity
        ):
            logger.info("Unbound clipboard snapshot discarded (role=server)")
            return False
        payload = self._clipboard_wire_payload(data)
        try:
            snapshot = decode_clipboard_message(payload)
        except Exception as error:
            logger.warning(
                "Remote clipboard snapshot rejected (%s)",
                error_name(error),
            )
            return False
        source_sequence = data.get("source_sequence")
        if type(source_sequence) is not int:
            offer = data.get("offer")
            source_sequence = (
                offer.get("sequence") if isinstance(offer, dict) else None
            )
        item = self._get_clipboard_hub().accept_ordinary(
            peer_identity,
            source_sequence,
            snapshot,
            source_domain=session_id,
        )
        if item is None:
            logger.info("Stale clipboard snapshot discarded (role=server)")
            return False
        logger.info(
            "Clipboard snapshot received (role=server source=%s revision=%d)",
            peer_identity,
            item.revision,
        )
        return True

    @staticmethod
    def _clipboard_wire_payload(data):
        return {
            key: value
            for key, value in data.items()
            if key in {"type", "version", "formats"}
        }

    def _get_clipboard_hub(self):
        hub = getattr(self, "clipboard_hub", None)
        if hub is not None:
            return hub
        self.server_machine_id = getattr(
            self,
            "server_machine_id",
            "server",
        )
        hub = ClipboardHub(self.server_machine_id)
        self.clipboard_hub = hub
        hub.register_endpoint(
            self.server_machine_id,
            self._deliver_clipboard_to_server,
        )
        return hub

    def _next_local_clipboard_sequence(self):
        sequence = getattr(self, "_local_clipboard_sequence", 0) + 1
        self._local_clipboard_sequence = sequence
        return sequence

    def _register_clipboard_endpoint(self, session_id):
        registry = getattr(self, "session_registry", None)
        session = None if registry is None else registry.get(session_id)
        if session is None or not session.ready:
            return False
        endpoint_ids = getattr(self, "_clipboard_endpoint_ids", None)
        if endpoint_ids is None:
            endpoint_ids = {}
            self._clipboard_endpoint_ids = endpoint_ids
        endpoint_ids[session_id] = session.peer_identity
        sessions_by_endpoint = getattr(
            self,
            "_clipboard_sessions_by_endpoint",
            None,
        )
        if sessions_by_endpoint is None:
            sessions_by_endpoint = {}
            self._clipboard_sessions_by_endpoint = sessions_by_endpoint
        sessions_by_endpoint[session.peer_identity] = session_id
        return self._get_clipboard_hub().register_endpoint(
            session.peer_identity,
            lambda item: self._deliver_clipboard_to_client(session_id, item),
            source_domain=session_id,
        )

    def _deliver_clipboard_to_server(self, item):
        with self._get_paste_route_lock():
            state = self._get_clipboard_offer_state()
            accepted = state.accept_cluster(
                item.revision,
                "client",
                item.kind,
                item.source_sequence,
                session_id="cluster",
            )
            if not accepted:
                return False
            self._apply_clipboard_offer_route()
            if item.kind != "ordinary" or item.snapshot is None:
                return True
            payload = encode_clipboard_message(item.snapshot)
            return self.clipboard.inject(payload)

    def _deliver_clipboard_to_client(self, session_id, item):
        offer = {
            "type": "clipboard_offer",
            "session_id": session_id,
            "revision": item.revision,
            "source": "server",
            "kind": item.kind,
            "sequence": item.source_sequence,
            "cluster_revision": item.revision,
            "source_id": item.source_id,
        }
        if item.kind != "ordinary" or item.snapshot is None:
            return self.control_network.send_message(
                offer,
                session_id=session_id,
            )
        payload = encode_clipboard_message(item.snapshot)
        payload.update({
            "cluster_revision": item.revision,
            "source_id": item.source_id,
            "source_sequence": item.source_sequence,
            "offer": offer,
        })
        return self.data_network.send_message(payload, session_id=session_id)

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
        if getattr(self, "clipboard_hub", None) is not None:
            return "cluster"
        network = getattr(self, "control_network", None)
        return getattr(network, "session_id", None)

    def _get_clipboard_offer_state(self):
        state = getattr(self, "clipboard_offer_state", None)
        if state is None:
            state = ClipboardOfferState("server")
            self.clipboard_offer_state = state
        session_id = self._clipboard_session_id()
        if session_id and state.session_id != session_id:
            state.start_session(session_id)
        return state

    def _apply_clipboard_offer_route(self):
        state = self._get_clipboard_offer_state()
        coordinator = getattr(self, "paste_coordinator", None)
        if coordinator is None:
            return False
        remote_destination = self._remote_destination_active()
        destination = "client" if remote_destination else "server"
        transfer_required = self._cluster_file_transfer_decision(
            state.current_offer,
            remote_destination=remote_destination,
        )
        if transfer_required is None:
            return coordinator.set_route(
                state.current_offer,
                destination,
            )
        return coordinator.set_route(
            state.current_offer,
            destination,
            transfer_required=transfer_required,
        )

    def _cluster_file_transfer_decision(self, offer, *, remote_destination):
        hub = getattr(self, "clipboard_hub", None)
        if hub is None or getattr(offer, "session_id", None) != "cluster":
            return None
        item = hub.latest_item
        router = getattr(self, "input_router", None)
        server_id = getattr(self, "server_machine_id", None)
        destination_id = (
            getattr(router, "active_machine_id", None)
            if remote_destination
            else server_id
        )
        route_matches = (
            item is not None
            and offer is not None
            and item.revision == offer.revision
            and item.kind == offer.kind
            and isinstance(item.source_id, str)
            and bool(item.source_id)
            and isinstance(destination_id, str)
            and bool(destination_id)
        )
        if route_matches and remote_destination:
            session = self._session_for_machine(destination_id)
            route_matches = (
                session is not None
                and session.session_id
                == getattr(router, "active_session_id", None)
            )
        if not route_matches:
            logger.info(
                "Cluster file paste route unavailable "
                "(offer_revision=%s hub_revision=%s remote=%s)",
                getattr(offer, "revision", None),
                getattr(item, "revision", None),
                remote_destination,
            )
            return False
        required = (
            item.kind == "files" and item.source_id != destination_id
        )
        logger.info(
            "Cluster file paste route selected "
            "(source=%s destination=%s transfer=%s)",
            item.source_id[-8:],
            destination_id[-8:],
            required,
        )
        return required

    def _refresh_active_destination_offer(self):
        if self._remote_destination_active():
            return None
        clipboard = getattr(self, "clipboard", None)
        refresh = getattr(clipboard, "refresh_offer", None)
        if refresh is None:
            return None
        kind = refresh()
        if kind is None:
            logger.info(
                "Paste deferred because the server clipboard could not be read"
            )
            return False
        self._apply_clipboard_offer_route()
        return kind

    def on_local_clipboard_offer(self, kind, sequence):
        with self._get_paste_route_lock():
            self._local_clipboard_sequence = max(
                sequence,
                getattr(self, "_local_clipboard_sequence", 0),
            )
            if not hasattr(self, "session_registry"):
                state = self._get_clipboard_offer_state()
                if state.session_id is None:
                    return False
                offer = state.observe_local(kind, sequence)
                self._apply_clipboard_offer_route()
                return self.control_network.send_message(offer.to_message())
            if kind == "files":
                item = self._get_clipboard_hub().accept_offer(
                    self.server_machine_id,
                    sequence,
                    kind,
                )
                if item is not None:
                    state = self._get_clipboard_offer_state()
                    state.accept_cluster(
                        item.revision,
                        "server",
                        kind,
                        sequence,
                        session_id="cluster",
                    )
                    self._apply_clipboard_offer_route()
                return item is not None
            else:
                self._pending_local_ordinary_sequence = sequence
                return True

    def on_remote_clipboard_offer(self, data):
        if isinstance(data, dict) and data.get("kind") == "files":
            session_id = data.get("session_id")
            peer_identity = data.get("peer_identity")
            registry = getattr(self, "session_registry", None)
            if registry is None:
                state = self._get_clipboard_offer_state()
                accepted = state.accept_remote(data)
                if accepted:
                    self._apply_clipboard_offer_route()
                return accepted
            session = registry.get(session_id)
            if (
                session is None
                or not session.ready
                or session.peer_identity != peer_identity
            ):
                return False
            item = self._get_clipboard_hub().accept_offer(
                peer_identity,
                data.get("sequence"),
                "files",
                source_domain=session_id,
            )
            if item is not None:
                # File routing must be ready before another input event arrives;
                # the hub's clipboard publication worker may still be busy.
                self._deliver_clipboard_to_server(item)
            return item is not None
        state = self._get_clipboard_offer_state()
        accepted = state.accept_remote(data)
        if accepted:
            self._apply_clipboard_offer_route()
        return accepted

    def _request_remote_file_paste(self):
        with self._get_paste_route_lock():
            router = getattr(self, 'input_router', None)
            active_session_id = (
                None if router is None else router.active_session_id
            )
            if active_session_id is not None:
                return self.control_network.send_message(
                    {'type': 'file_paste_intent'},
                    session_id=active_session_id,
                )
            return self.file_paste_service.request_paste()

    def _remote_destination_active(self):
        router = getattr(self, 'input_router', None)
        return router is not None and router.active_session_id is not None

    def on_file_manifest_request(self, data):
        router = getattr(self, "cluster_file_router", None)
        if router is None:
            return self.file_paste_service.queue_manifest_request(data)
        return self._handle_cluster_file_control(
            data.get("peer_identity"),
            data,
        )

    def on_file_manifest_response(self, data):
        router = getattr(self, "cluster_file_router", None)
        if router is None:
            return self.file_paste_service.on_manifest_response(data)
        return self._handle_cluster_file_control(
            data.get("peer_identity"),
            data,
        )

    def on_file_manifest_failed(self, data):
        router = getattr(self, "cluster_file_router", None)
        if router is None:
            return self.file_paste_service.on_manifest_failed(data)
        return self._handle_cluster_file_control(
            data.get("peer_identity"),
            data,
        )

    def on_file_manifest_ack(self, data):
        router = getattr(self, "cluster_file_router", None)
        if router is None:
            return self.file_paste_service.on_manifest_ack(data)
        return self._handle_cluster_file_control(
            data.get("peer_identity"),
            data,
        )

    def _cluster_endpoint_available(self, endpoint_id):
        if endpoint_id == self.server_machine_id:
            return True
        return self._session_for_machine(endpoint_id) is not None

    def _send_cluster_file_control(self, endpoint_id, message):
        if endpoint_id == self.server_machine_id:
            return self._dispatch_local_file_control(message)
        session = self._session_for_machine(endpoint_id)
        if session is None:
            return False
        return self.control_network.send_message(
            message,
            session_id=session.session_id,
        )

    def _send_cluster_file_frame(self, endpoint_id, metadata, payload=b""):
        if endpoint_id == self.server_machine_id:
            return self.cluster_file_lane.deliver_local(metadata, payload)
        session = self._session_for_machine(endpoint_id)
        if session is None:
            return False
        try:
            return self.file_network.send(
                metadata,
                payload,
                session_id=session.session_id,
            )
        except (ConnectionError, OSError):
            return False

    def _dispatch_local_file_control(self, message):
        handlers = {
            "file_manifest_request": self.file_paste_service.queue_manifest_request,
            "file_manifest_response": self.file_paste_service.on_manifest_response,
            "file_manifest_failed": self.file_paste_service.on_manifest_failed,
            "file_manifest_ack": self.file_paste_service.on_manifest_ack,
        }
        handler = handlers.get(message.get("type"))
        return False if handler is None else handler(message)

    def _handle_cluster_file_control(self, origin_id, message):
        if not isinstance(message, dict) or not isinstance(origin_id, str):
            return False
        if origin_id != self.server_machine_id:
            session_id = message.get("session_id")
            session = self.session_registry.get(session_id)
            if (
                session is None
                or not session.ready
                or session.peer_identity != origin_id
            ):
                return False
        message_type = message.get("type")
        if message_type == "file_manifest_request":
            job = self.cluster_file_router.request_paste(
                origin_id,
                message.get("request_id"),
                supported_hash_algorithms=message.get("supported_hash_algorithms"),
            )
            if job is not None:
                return True
            return self._send_cluster_file_control(origin_id, {
                "type": "file_manifest_failed",
                "request_id": message.get("request_id"),
                "error": "FileRouteUnavailable",
            })
        if message_type == "file_manifest_response":
            return self.cluster_file_router.on_manifest_response(origin_id, message)
        if message_type == "file_manifest_failed":
            return self.cluster_file_router.on_manifest_failed(origin_id, message)
        if message_type == "file_manifest_ack":
            return self.cluster_file_router.on_manifest_ack(origin_id, message)
        return False

    def _get_role_swap_lock(self):
        lock = self.__dict__.get("_role_swap_lock")
        if lock is None:
            lock = threading.Lock()
            self._role_swap_lock = lock
        return lock

    def one_to_one_session(self):
        if self.__dict__.get("_role_swap_transaction") is not None:
            return None
        if self.__dict__.get("_topology_transaction") is not None:
            return None
        return is_one_to_one_server(self)

    def _notify_role_swap_availability(self, available):
        available = bool(available)
        with self._get_role_swap_lock():
            previous = self.__dict__.get("_last_role_swap_available")
            if previous is available:
                return
            self._last_role_swap_available = available
        callback = self.__dict__.get("on_role_swap_availability_changed")
        if callable(callback):
            try:
                callback(available)
            except Exception as error:
                logger.debug(
                    "Could not notify role swap availability (%s)",
                    error_name(error),
                )

    def _broadcast_role_swap_availability(self):
        available = self.one_to_one_session() is not None
        network = self.__dict__.get("control_network")
        registry = self.__dict__.get("session_registry")
        if (
            self.__dict__.get("_running", False)
            and network is not None
            and registry is not None
        ):
            message = {"type": "role_swap_availability", "available": available}
            for session in tuple(registry.ready_sessions()):
                try:
                    network.send_message(message, session_id=session.session_id)
                except Exception as error:
                    logger.debug(
                        "Could not broadcast role swap availability (%s)",
                        error_name(error),
                    )
        self._notify_role_swap_availability(available)
        return available

    def pause_for_role_swap(self):
        was_suspended = bool(getattr(self, "routing_suspended", False))
        self.routing_suspended = True
        coordinator = getattr(self, "browser_handoff_coordinator", None)
        if coordinator is not None:
            coordinator.cancel()
        router = getattr(self, "input_router", None)
        if router is not None:
            router.pause("role swap", restore_center=False)
        else:
            self._release_forwarded_keys()
        input_handler = getattr(self, "input_handler", None)
        if input_handler is not None:
            input_handler.stop()
        pressed = self.__dict__.get("pressed_keys")
        if pressed is not None:
            pressed.clear()
        clipboard_hub = getattr(self, "clipboard_hub", None)
        if clipboard_hub is not None:
            clipboard_hub.pause_delivery()
        file_router = getattr(self, "cluster_file_router", None)
        if file_router is not None:
            file_router.pause()
        return was_suspended

    def resume_after_role_swap(self, was_suspended):
        self.routing_suspended = bool(was_suspended)
        file_router = getattr(self, "cluster_file_router", None)
        if file_router is not None:
            file_router.resume()
        clipboard_hub = getattr(self, "clipboard_hub", None)
        if clipboard_hub is not None:
            clipboard_hub.resume_delivery()
        router = getattr(self, "input_router", None)
        if not self.routing_suspended and router is not None:
            router.resume()
            input_handler = getattr(self, "input_handler", None)
            if input_handler is not None:
                input_handler.start_edge_detection()
        self._broadcast_role_swap_availability()

    def _local_server_mac_for_session(self, session_id):
        network = self.__dict__.get("control_network")
        if network is None or not hasattr(network, "connection"):
            return None
        conn = network.connection(session_id)
        sock = getattr(conn, "sock", None) if conn is not None else None
        if sock is None:
            return None
        try:
            local_ip = sock.getsockname()[0]
        except OSError:
            return None
        return local_mac_for_ip(local_ip) if is_lan_ipv4(local_ip) else None

    def on_role_swap_request(self, data):
        if not isinstance(data, dict):
            return False
        session_id = data.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return False
        sole = self.one_to_one_session()
        if sole is None or sole.session_id != session_id:
            reason = "not_one_to_one" if is_one_to_one_server(self) is None else "busy"
            self.control_network.send_message(
                {"type": "role_swap_rejected", "reason": reason},
                session_id=session_id,
            )
            return False
        callback = self.__dict__.get("on_role_swap_requested")
        if not callable(callback):
            self.control_network.send_message(
                {"type": "role_swap_rejected", "reason": "unsupported"},
                session_id=session_id,
            )
            return False
        callback(session_id)
        return True

    def initiate_role_swap(
        self,
        *,
        session_id,
        layout_payload=None,
        validate_accept=None,
        on_complete=None,
        prepare_timeout=ROLE_SWAP_PREPARE_TIMEOUT,
        commit_ack_timeout=ROLE_SWAP_COMMIT_ACK_TIMEOUT,
        ephemeral_swap_secret=None,
    ):
        lock = self._get_role_swap_lock()
        with lock:
            if self.__dict__.get("_role_swap_transaction") is not None:
                return False
            if self.__dict__.get("_topology_transaction") is not None:
                return False
            sole = is_one_to_one_server(self)
            if sole is None or sole.session_id != session_id:
                return False
            swap_id = uuid.uuid4().hex
            condition = threading.Condition(lock)
            transaction = {
                "swap_id": swap_id,
                "session_id": session_id,
                "condition": condition,
                "accepted": False,
                "accept_payload": None,
                "rejected_reason": None,
                "commit_sent": False,
                "commit_acked": False,
                "disconnected": False,
                "shutdown": False,
            }
            self._role_swap_transaction = transaction

        self._notify_role_swap_availability(False)
        was_suspended = self.pause_for_role_swap()
        prepare_msg = {
            "type": "role_swap_prepare",
            "swap_id": swap_id,
            "server_machine_id": self.server_machine_id,
            "server_windows_name": self.server_windows_name,
            "server_port": self.control_network.port,
        }
        server_mac = self._local_server_mac_for_session(session_id)
        if server_mac is not None:
            prepare_msg["server_mac_address"] = server_mac
        if layout_payload is not None:
            prepare_msg["layout"] = layout_payload
        if isinstance(ephemeral_swap_secret, str) and ephemeral_swap_secret:
            prepare_msg["swap_secret"] = ephemeral_swap_secret

        def complete(outcome):
            if callable(on_complete):
                on_complete(outcome)

        def clear_tx():
            with lock:
                if self.__dict__.get("_role_swap_transaction") is transaction:
                    self._role_swap_transaction = None

        if not self.control_network.send_message(prepare_msg, session_id=session_id):
            clear_tx()
            self.resume_after_role_swap(True)
            complete(RoleSwapOutcome(committed=False, reason="disconnected", swap_id=swap_id))
            return False

        def finish():
            with condition:
                condition.wait_for(
                    lambda: transaction["accepted"]
                    or transaction["rejected_reason"] is not None
                    or transaction["disconnected"]
                    or transaction["shutdown"],
                    prepare_timeout,
                )
                shutdown = transaction["shutdown"]
                disconnected = transaction["disconnected"]
                rejected_reason = transaction["rejected_reason"]
                accepted = transaction["accepted"]
                accept_payload = transaction["accept_payload"]

            if shutdown:
                clear_tx()
                complete(RoleSwapOutcome(committed=False, reason="cancelled", swap_id=swap_id))
                return
            if disconnected:
                clear_tx()
                self.resume_after_role_swap(True)
                complete(RoleSwapOutcome(committed=False, reason="disconnected", swap_id=swap_id))
                return
            if rejected_reason is not None:
                clear_tx()
                self.resume_after_role_swap(was_suspended)
                complete(RoleSwapOutcome(committed=False, reason=rejected_reason, swap_id=swap_id))
                return
            if not accepted:
                self.control_network.send_message(
                    {"type": "role_swap_abort", "swap_id": swap_id, "reason": "timeout"},
                    session_id=session_id,
                )
                clear_tx()
                self.resume_after_role_swap(was_suspended)
                complete(RoleSwapOutcome(committed=False, reason="timeout", swap_id=swap_id))
                return

            try:
                validated = validate_role_swap_accept(accept_payload, expected_swap_id=swap_id)
                if callable(validate_accept) and not validate_accept(validated):
                    raise ValueError("identity_changed")
            except ValueError as error:
                reason = "identity_changed" if str(error) == "identity_changed" else "unsupported"
                self.control_network.send_message(
                    {"type": "role_swap_abort", "swap_id": swap_id, "reason": reason},
                    session_id=session_id,
                )
                clear_tx()
                self.resume_after_role_swap(was_suspended)
                complete(RoleSwapOutcome(committed=False, reason=reason, swap_id=swap_id))
                return

            with condition:
                if transaction["shutdown"]:
                    clear_tx()
                    complete(RoleSwapOutcome(committed=False, reason="cancelled", swap_id=swap_id))
                    return
                if transaction["disconnected"]:
                    clear_tx()
                    self.resume_after_role_swap(True)
                    complete(RoleSwapOutcome(committed=False, reason="disconnected", swap_id=swap_id))
                    return
                sole = is_one_to_one_server(self)
                not_one_to_one = sole is None or sole.session_id != session_id
                if not not_one_to_one:
                    transaction["commit_sent"] = True

            if not_one_to_one:
                self.control_network.send_message(
                    {"type": "role_swap_abort", "swap_id": swap_id, "reason": "not_one_to_one"},
                    session_id=session_id,
                )
                clear_tx()
                self.resume_after_role_swap(was_suspended)
                complete(RoleSwapOutcome(committed=False, reason="not_one_to_one", swap_id=swap_id))
                return

            if not self.control_network.send_message(
                {"type": "role_swap_commit", "swap_id": swap_id},
                session_id=session_id,
            ):
                clear_tx()
                self.resume_after_role_swap(True)
                complete(RoleSwapOutcome(committed=False, reason="disconnected", swap_id=swap_id))
                return

            with condition:
                condition.wait_for(
                    lambda: transaction["commit_acked"]
                    or transaction["disconnected"]
                    or transaction["shutdown"],
                    commit_ack_timeout,
                )
                shutdown_after_commit = transaction["shutdown"]

            clear_tx()
            if shutdown_after_commit:
                complete(RoleSwapOutcome(committed=False, reason="cancelled", swap_id=swap_id))
                return
            complete(RoleSwapOutcome(committed=True, swap_id=swap_id, accept=validated))

        threading.Thread(target=finish, name="role-swap-coordinator", daemon=True).start()
        return True

    def on_role_swap_accept(self, data):
        if not isinstance(data, dict):
            return False
        lock = self._get_role_swap_lock()
        with lock:
            transaction = self.__dict__.get("_role_swap_transaction")
            if transaction is None:
                return False
            if data.get("session_id") != transaction["session_id"]:
                return False
            if data.get("swap_id") != transaction["swap_id"]:
                return False
            try:
                validated = validate_role_swap_accept(data, expected_swap_id=transaction["swap_id"])
            except ValueError:
                transaction["rejected_reason"] = "unsupported"
                transaction["condition"].notify_all()
                return False
            transaction["accept_payload"] = validated
            transaction["accepted"] = True
            transaction["condition"].notify_all()
            return True

    def on_role_swap_rejected(self, data):
        if not isinstance(data, dict):
            return False
        lock = self._get_role_swap_lock()
        with lock:
            transaction = self.__dict__.get("_role_swap_transaction")
            if transaction is None:
                return False
            if data.get("session_id") != transaction["session_id"]:
                return False
            swap_id = data.get("swap_id")
            if swap_id is not None and swap_id != transaction["swap_id"]:
                return False
            raw_reason = data.get("reason")
            transaction["rejected_reason"] = (
                raw_reason if raw_reason in ROLE_SWAP_REASONS else "cancelled"
            )
            transaction["condition"].notify_all()
            return True

    def on_role_swap_commit_ack(self, data):
        if not isinstance(data, dict):
            return False
        lock = self._get_role_swap_lock()
        with lock:
            transaction = self.__dict__.get("_role_swap_transaction")
            if transaction is None:
                return False
            if data.get("session_id") != transaction["session_id"]:
                return False
            if data.get("swap_id") != transaction["swap_id"]:
                return False
            transaction["commit_acked"] = True
            transaction["condition"].notify_all()
            return True

    def _abort_role_swap_transaction(self, session_id=None, shutdown=False):
        lock = self.__dict__.get("_role_swap_lock")
        if lock is None:
            return False
        with lock:
            transaction = self.__dict__.get("_role_swap_transaction")
            if transaction is None:
                return False
            if session_id is not None and session_id != transaction["session_id"]:
                return False
            if session_id is not None:
                transaction["disconnected"] = True
            if shutdown:
                transaction["shutdown"] = True
            transaction["condition"].notify_all()
            return True

    # ------------------------------------------------------------------
    # Configured Networks verification, discovery & enrollment
    # ------------------------------------------------------------------

    def _handle_peer_ip_blocked(self, ip, reason):
        logger.warning(
            "Temporarily blocked peer IP %s after repeated failures (%s)",
            ip,
            reason,
        )
        callback = self.__dict__.get("on_peer_ip_blocked")
        if callable(callback):
            try:
                callback(ip, reason)
            except Exception as error:
                logger.debug("IP block callback failed (%s)", error_name(error))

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

    def _verify_configured_network_member(self, network_id, peer_identity):
        pinned_id = self.__dict__.get("configured_network_id")
        if pinned_id is not None and network_id != pinned_id:
            return None
        store = self._get_cn_store()
        network = store.find_network(network_id)
        if network is None:
            return None
        if pinned_id is None and not network.auto_connect:
            return None
        if network.port != self.control_network.port:
            return None
        if network.local_role(self.server_machine_id) != "server":
            return None
        member = network.member_by_id(peer_identity)
        if member is None or member.role != "client":
            return None
        return network, member

    def _get_cn_presence_engine(self):
        engine = self.__dict__.get("_cn_presence_engine")
        if engine is None:
            from app.network_watcher import ConfiguredNetworkPresenceEngine

            engine = ConfiguredNetworkPresenceEngine(
                store=self._get_cn_store(),
                local_machine_id=self.server_machine_id,
                enable_system_monitors=False,
            )
            self._cn_presence_engine = engine
        return engine

    def _matching_server_configured_networks(self, *, include_connected=False):
        pinned_id = self.__dict__.get("configured_network_id")
        port = self.control_network.port
        if pinned_id is not None:
            store = self._get_cn_store()
            net = store.find_network(pinned_id)
            candidates = (
                [net]
                if net is not None
                and net.port == port
                and net.local_role(self.server_machine_id) == "server"
                else []
            )
        else:
            if self.__dict__.get("configured_network_store") is None:
                from app.configured_networks import DEFAULT_CONFIGURED_NETWORKS_ROOT

                if not (DEFAULT_CONFIGURED_NETWORKS_ROOT / "networks.dpapi").exists():
                    return []
            store = self._get_cn_store()
            candidates = [
                net
                for net in store.load_networks()
                if net.auto_connect
                and net.port == port
                and net.local_role(self.server_machine_id) == "server"
                and not store.is_manually_disconnected(net.network_id)
            ]
        if include_connected or not candidates:
            return candidates
        ready_ids = {session.peer_identity for session in self.session_registry.ready_sessions()}
        return [
            net
            for net in candidates
            if not {member.machine_id for member in net.client_members()}.issubset(ready_ids)
        ]

    def announce_configured_networks(self, *, reason="server_start", include_connected=False):
        if not getattr(self, "_running", False):
            return False
        discovery = getattr(self, "lan_discovery", None)
        if discovery is None or not hasattr(discovery, "send_datagram"):
            return False
        networks = self._matching_server_configured_networks(include_connected=include_connected)
        if not networks:
            return False
        stop_event = self.__dict__.get("_cn_announce_stop")
        return self._get_cn_presence_engine().trigger_external_announce_burst(
            networks,
            discovery.send_datagram,
            reason=reason,
            stop_event=stop_event,
        )

    def _handle_cn_discovery_packet(self, data, sender_addr, reply_send):
        engine = self._get_cn_presence_engine()
        handler = engine.build_server_packet_handler(
            self.control_network.port,
            active_network_id=self.__dict__.get("configured_network_id"),
        )
        handler(data, sender_addr, reply_send)

    def _get_cn_enroll_lock(self):
        lock = self.__dict__.get("_cn_enroll_lock")
        if lock is None:
            lock = threading.Lock()
            self._cn_enroll_lock = lock
        return lock

    def _abort_cn_enrollment(self):
        lock = self.__dict__.get("_cn_enroll_lock")
        if lock is None:
            return False
        with lock:
            tx = self.__dict__.get("_cn_enroll_tx")
            if tx is None:
                return False
            tx["aborted"] = True
            tx["condition"].notify_all()
            return True

    def on_configured_network_request_message(self, data):
        if not isinstance(data, dict):
            return False
        session_id = data.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return False
        session = self.session_registry.get(session_id)
        if session is None or not session.ready:
            self.control_network.send_message(
                {"type": "configured_network_rejected", "reason": "not_ready"},
                session_id=session_id,
            )
            return False
        callback = self.__dict__.get("on_configured_network_request")
        if not callable(callback):
            self.control_network.send_message(
                {"type": "configured_network_rejected", "reason": "unsupported"},
                session_id=session_id,
            )
            return False
        network_name = data.get("network_name")
        if not isinstance(network_name, str) or not network_name.strip():
            network_name = None
        callback(session_id, network_name)
        return True

    def enroll_configured_network(
        self,
        *,
        network_name=None,
        topology_dict=None,
        store=None,
        existing_network_id=None,
        preserve_network_key=False,
        silent=False,
        on_complete=None,
        timeout=8.0,
    ):
        from app.configured_networks import (
            ConfiguredMember,
            ConfiguredNetwork,
            default_network_name,
            generate_network_id,
            generate_network_key,
            serialize_topology_for_network,
            sign_enroll_bundle,
            verify_enroll_pop,
        )

        def finish_cb(success, network, error_msg):
            if callable(on_complete):
                on_complete(success, network, error_msg)

        sessions = tuple(self.session_registry.ready_sessions())
        if not sessions:
            finish_cb(False, None, "Connect at least one Client before configuring a network.")
            return False

        lock = self._get_cn_enroll_lock()
        with lock:
            if self.__dict__.get("_cn_enroll_tx") is not None:
                finish_cb(False, None, "Network configuration is already in progress.")
                return False
            enroll_id = secrets.token_hex(16)
            condition = threading.Condition(lock)
            target_ids = frozenset(session.session_id for session in sessions)
            tx = {
                "enroll_id": enroll_id,
                "target_ids": target_ids,
                "sessions": {session.session_id: session for session in sessions},
                "offers": {},
                "acks": set(),
                "rejected_reason": None,
                "aborted": False,
                "condition": condition,
            }
            self._cn_enroll_tx = tx

        cn_store = store or self._get_cn_store()
        try:
            server_priv, server_pub = self._load_configured_signing_key()
            server_cert_fp = self.identity.fingerprint.lower()
        except Exception as error:
            with lock:
                if self.__dict__.get("_cn_enroll_tx") is tx:
                    self._cn_enroll_tx = None
            finish_cb(False, None, f"Could not load local signing key ({error_name(error)}).")
            return False

        prepare_sent = True
        for session in sessions:
            msg = {
                "type": "configured_network_enroll_prepare",
                "enroll_id": enroll_id,
                "server_machine_id": self.server_machine_id,
                "server_windows_name": self.server_windows_name,
                "server_public_key": server_pub,
                "server_cert_fingerprint": server_cert_fp,
                "port": self.control_network.port,
            }
            if not self.control_network.send_message(msg, session_id=session.session_id):
                prepare_sent = False
                break

        if not prepare_sent:
            with lock:
                if self.__dict__.get("_cn_enroll_tx") is tx:
                    self._cn_enroll_tx = None
            finish_cb(False, None, "Could not reach all connected Clients to configure the network.")
            return False

        def _coordinate():
            try:
                with condition:
                    condition.wait_for(
                        lambda: len(tx["offers"]) == len(target_ids)
                        or tx["rejected_reason"] is not None
                        or tx["aborted"],
                        timeout,
                    )
                    aborted = tx["aborted"]
                    rejected = tx["rejected_reason"]
                    offers = dict(tx["offers"])
                if aborted:
                    finish_cb(False, None, "Network configuration was cancelled.")
                    return
                if rejected is not None:
                    finish_cb(False, None, f"Client rejected network configuration ({rejected}).")
                    return
                if len(offers) != len(target_ids):
                    finish_cb(False, None, "Timed out waiting for Client identity keys.")
                    return

                server_mac = self._local_server_mac_for_session(sessions[0].session_id)
                members = [
                    ConfiguredMember(
                        machine_id=self.server_machine_id,
                        windows_name=self.server_windows_name,
                        role="server",
                        public_key=server_pub,
                        cert_fingerprint=server_cert_fp,
                        mac=server_mac,
                    )
                ]
                client_names = []
                for session in sessions:
                    offer = offers[session.session_id]
                    if offer.get("machine_id") != session.peer_identity:
                        raise ValueError("Client machine identity mismatch.")
                    if not verify_enroll_pop(
                        enroll_id=enroll_id,
                        client_machine_id=offer["machine_id"],
                        client_public_key=offer["public_key"],
                        client_cert_fp=offer["cert_fingerprint"],
                        signature_b64=offer["pop_sig"],
                    ):
                        raise ValueError("Client identity signature could not be verified.")
                    member_mac = session.peer_mac or normalize_mac(offer.get("mac_address"))
                    member_name = offer.get("windows_name") or session.windows_name
                    client_names.append(member_name)
                    members.append(
                        ConfiguredMember(
                            machine_id=offer["machine_id"],
                            windows_name=member_name,
                            role="client",
                            public_key=offer["public_key"],
                            cert_fingerprint=offer["cert_fingerprint"],
                            mac=member_mac,
                        )
                    )

                existing = None
                if existing_network_id:
                    existing = cn_store.find_network(existing_network_id)
                if existing is None:
                    existing = cn_store.find_matching_network(
                        self.server_machine_id,
                        [session.peer_identity for session in sessions],
                        port=self.control_network.port,
                    )
                network_id = existing.network_id if existing is not None else generate_network_id()
                resolved_name = (
                    network_name.strip()
                    if isinstance(network_name, str) and network_name.strip()
                    else (
                        existing.name
                        if existing is not None
                        else default_network_name(self.server_windows_name, client_names)
                    )
                )
                topology_payload = serialize_topology_for_network(topology_dict)
                if topology_payload is None and existing is not None:
                    topology_payload = existing.topology
                target_member_ids = frozenset(member.machine_id for member in members)
                network_key = (
                    existing.network_key
                    if preserve_network_key and existing is not None and existing.member_id_set() == target_member_ids
                    else generate_network_key()
                )
                network = ConfiguredNetwork(
                    network_id=network_id,
                    name=resolved_name,
                    network_key=network_key,
                    port=self.control_network.port,
                    members=tuple(members),
                    auto_connect=existing.auto_connect if existing is not None else True,
                    topology=topology_payload,
                )
                bundle_sig = sign_enroll_bundle(server_priv, enroll_id=enroll_id, network=network)
                commit_msg = {
                    "type": "configured_network_enroll_commit",
                    "enroll_id": enroll_id,
                    "network": network.to_dict(),
                    "server_sig": bundle_sig,
                    "silent": bool(silent),
                }
                for session in sessions:
                    if not self.control_network.send_message(commit_msg, session_id=session.session_id):
                        raise ConnectionError("Could not send configured network bundle to Client.")

                with condition:
                    condition.wait_for(
                        lambda: len(tx["acks"]) == len(target_ids)
                        or tx["rejected_reason"] is not None
                        or tx["aborted"],
                        timeout,
                    )
                    aborted = tx["aborted"]
                    rejected = tx["rejected_reason"]
                    acked = len(tx["acks"]) == len(target_ids)
                if aborted:
                    finish_cb(False, None, "Network configuration was cancelled.")
                    return
                if rejected is not None:
                    finish_cb(False, None, f"Client rejected network commit ({rejected}).")
                    return
                if not acked:
                    finish_cb(False, None, "Timed out waiting for Client confirmation.")
                    return

                stored = cn_store.upsert_network(network)
                self.configured_network_id = stored.network_id
                for session in sessions:
                    session.configured_network_id = stored.network_id
                finish_cb(True, stored, None)
            except Exception as error:
                for session in sessions:
                    try:
                        self.control_network.send_message(
                            {
                                "type": "configured_network_rejected",
                                "enroll_id": enroll_id,
                                "reason": "failed",
                            },
                            session_id=session.session_id,
                        )
                    except Exception:
                        pass
                finish_cb(False, None, str(error) if isinstance(error, ValueError) else error_name(error))
            finally:
                with lock:
                    if self.__dict__.get("_cn_enroll_tx") is tx:
                        self._cn_enroll_tx = None

        threading.Thread(target=_coordinate, name="conduit-cn-enroll", daemon=True).start()
        return True

    def on_configured_network_enroll_offer(self, data):
        if not isinstance(data, dict):
            return False
        lock = self._get_cn_enroll_lock()
        with lock:
            tx = self.__dict__.get("_cn_enroll_tx")
            if tx is None or data.get("enroll_id") != tx["enroll_id"]:
                return False
            session_id = data.get("session_id")
            if session_id not in tx["target_ids"]:
                return False
            tx["offers"][session_id] = dict(data)
            tx["condition"].notify_all()
            return True

    def on_configured_network_enroll_ack(self, data):
        if not isinstance(data, dict):
            return False
        lock = self._get_cn_enroll_lock()
        with lock:
            tx = self.__dict__.get("_cn_enroll_tx")
            if tx is None or data.get("enroll_id") != tx["enroll_id"]:
                return False
            session_id = data.get("session_id")
            if session_id not in tx["target_ids"]:
                return False
            tx["acks"].add(session_id)
            tx["condition"].notify_all()
            return True

    def sync_configured_network_topology(self, network_id, topology_obj, *, store=None):
        from app.configured_networks import (
            serialize_topology_for_network,
            sign_topology_sync,
        )

        cn_store = store or self._get_cn_store()
        existing = cn_store.find_network(network_id)
        if existing is None or existing.server_member().machine_id != self.server_machine_id:
            return False
        topology_payload = serialize_topology_for_network(topology_obj)
        cn_store.update_topology(existing.network_id, topology_payload)
        try:
            server_priv, _pub = self._load_configured_signing_key()
            updated_at = round(time.time(), 3)
            sig = sign_topology_sync(
                server_priv,
                network_id=existing.network_id,
                topology_dict=topology_payload,
                updated_at=updated_at,
            )
        except Exception as error:
            logger.debug("Could not sign configured network topology sync (%s)", error_name(error))
            return False
        member_ids = existing.member_id_set()
        msg = {
            "type": "configured_network_topology_sync",
            "network_id": existing.network_id,
            "topology": topology_payload,
            "updated_at": updated_at,
            "server_sig": sig,
        }
        for session in self.session_registry.ready_sessions():
            if session.peer_identity in member_ids:
                try:
                    self.control_network.send_message(msg, session_id=session.session_id)
                except Exception as error:
                    logger.debug("Could not send configured network topology sync (%s)", error_name(error))
        return True

    def on_configured_network_rejected(self, data):
        if not isinstance(data, dict):
            return False
        lock = self._get_cn_enroll_lock()
        with lock:
            tx = self.__dict__.get("_cn_enroll_tx")
            if tx is None:
                return False
            enroll_id = data.get("enroll_id")
            if enroll_id is not None and enroll_id != tx["enroll_id"]:
                return False
            session_id = data.get("session_id")
            if session_id not in tx["target_ids"]:
                return False
            reason = data.get("reason")
            tx["rejected_reason"] = str(reason)[:64] if reason else "rejected"
            tx["condition"].notify_all()
            return True
