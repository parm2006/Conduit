"""Deadline-bound TLS control and clipboard lanes."""

import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import ssl
import struct
import threading
import time
from enum import Enum

from app.crypto import load_identity
from app.ports import DEFAULT_BASE_PORT
from app.listener_socket import configure_listener_socket
from app.safe_errors import error_name, public_error_message
from app.machine_identity import windows_machine_id
from app.machine_network import is_lan_ipv4, local_mac_for_ip, mac_for_ipv4, normalize_mac
from app.session import (
    AdmissionOutcome,
    CLIENT_SLOT_COLORS,
    SessionAuthenticationError,
    SessionRegistry,
)
from app.trust import PeerTrustStore, PendingPeerTrust
from app.wire_stealth import (
    PeerAuthGuard,
    recv_and_verify_tcp_knock,
    send_tcp_knock,
)


logger = logging.getLogger(__name__)
_HEADER = struct.Struct(">I")
MAX_MESSAGE_SIZE = 64 * 1024 * 1024
MAX_AUTH_MESSAGE_SIZE = 4096


class NetworkProtocolError(ValueError):
    safe_for_user = True


class PairingRequired(ConnectionError):
    safe_for_user = True


class PairingDeclined(ConnectionError):
    safe_for_user = True


class PairingTimeout(ConnectionError):
    safe_for_user = True


class PeerIdentityChanged(ConnectionError):
    safe_for_user = True


class IncorrectPassword(ConnectionError):
    safe_for_user = True


class ServerUnavailable(ConnectionError):
    safe_for_user = True


class ConnectionTimedOut(TimeoutError):
    safe_for_user = True


class SecureConnectionFailed(ConnectionError):
    safe_for_user = True


class SecureLaneAuthenticationFailed(ConnectionError):
    safe_for_user = True


class ServerAtCapacity(ConnectionError):
    safe_for_user = True


def _actionable_connection_error(error, role):
    if getattr(error, "safe_for_user", False):
        return error
    if isinstance(error, (socket.timeout, TimeoutError)):
        return ConnectionTimedOut(
            "Connection timed out. Check the server address and network, then try again."
        )
    if isinstance(error, ssl.SSLError):
        return SecureConnectionFailed(
            "Could not establish a secure connection. Restart Conduit on both computers and try again."
        )
    if isinstance(error, (ConnectionRefusedError, socket.gaierror, OSError)):
        return ServerUnavailable(
            "Could not reach the server. Check its address, port, and that Conduit is running."
        )
    if isinstance(error, SessionAuthenticationError) and role != "control":
        return SecureLaneAuthenticationFailed(
            "The secure session could not be completed. Reconnect and try again."
        )
    return error


class ConnectionPhase(str, Enum):
    DISCONNECTED = "disconnected"
    TLS_CANDIDATE = "tls_candidate"
    AWAITING_APPROVAL = "awaiting_approval"
    AUTHENTICATING = "authenticating"
    BINDING_LANES = "binding_lanes"
    CONNECTED = "connected"
    FAILED = "failed"


def _tls_client_context():
    # Conduit authenticates its self-signed peer with an explicit certificate
    # fingerprint, so loading the platform CA store is unnecessary.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


_READ_CHUNK_SIZE = 65536
_WRITE_CHUNK_SIZE = 65536


def _configure_tcp_keepalive(sock):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except (OSError, AttributeError):
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except (OSError, AttributeError):
        pass
    if os.name == "nt" and hasattr(sock, "ioctl") and hasattr(sock, "SIO_KEEPALIVE_VALS"):
        try:
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 3000))
        except (OSError, AttributeError, ValueError):
            pass


def _read_exact(conn, size, on_progress=None):
    data = bytearray()
    while len(data) < size:
        packet = conn.recv(min(size - len(data), _READ_CHUNK_SIZE))
        if not packet:
            raise ConnectionError("connection closed")
        data.extend(packet)
        if on_progress is not None:
            on_progress()
    return bytes(data)


def _read_message(conn, max_size=MAX_MESSAGE_SIZE, on_progress=None):
    size = _HEADER.unpack(_read_exact(conn, _HEADER.size, on_progress=on_progress))[0]
    if size > max_size:
        raise NetworkProtocolError("message exceeds the size limit")
    try:
        value = json.loads(
            _read_exact(conn, size, on_progress=on_progress).decode("utf-8")
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise NetworkProtocolError("message contains invalid JSON") from error
    if not isinstance(value, dict):
        raise NetworkProtocolError("message must be a JSON object")
    return value


def _encode_message(value):
    try:
        payload = json.dumps(value, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise NetworkProtocolError("message is not valid JSON") from error
    if len(payload) > MAX_MESSAGE_SIZE:
        raise NetworkProtocolError("message exceeds the size limit")
    return _HEADER.pack(len(payload)) + payload


def _write_message(conn, value):
    conn.sendall(_encode_message(value))


class NetworkNode:
    def __init__(self, heartbeat_interval=2.0, heartbeat_timeout=30.0):
        self.sock = None
        self.connected = False
        self.authenticated = False
        self.callbacks = {}
        self.receive_thread = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._generation = 0
        self._heartbeat_interval = float(heartbeat_interval)
        self._heartbeat_timeout = float(heartbeat_timeout)
        self._heartbeat_stop = threading.Event()
        self._heartbeat_wake = threading.Event()
        self._heartbeat_ack_pending = False
        self._last_received = 0.0
        self._heartbeat_thread = None
        self._watchdog_thread = None

    def register_callback(self, event_type, callback):
        self.callbacks.setdefault(event_type, []).append(callback)

    def unregister_callback(self, event_type, callback):
        callbacks = self.callbacks.get(event_type)
        if not callbacks:
            return False
        try:
            callbacks.remove(callback)
            return True
        except ValueError:
            return False

    def peer_certificate_fingerprint(self):
        with self._state_lock:
            sock = self.sock
        if sock is None or not hasattr(sock, "getpeercert"):
            raise RuntimeError("there is no live TLS peer certificate")
        certificate = sock.getpeercert(binary_form=True)
        if not certificate:
            raise RuntimeError("there is no live TLS peer certificate")
        return hashlib.sha256(certificate).hexdigest()

    def trigger_callbacks(self, event_type, data):
        for callback in tuple(self.callbacks.get(event_type, ())):
            try:
                callback(data)
            except Exception as error:
                logger.error(
                    "Network callback failed for event %s (%s)",
                    event_type, error_name(error),
                )

    def _attach_socket(self, conn):
        with self._state_lock:
            previous = self.sock
            previous_stop = self._heartbeat_stop
            previous_wake = getattr(self, "_heartbeat_wake", None)
            self._generation += 1
            generation = self._generation
            self.sock = conn
            self.connected = True
            self.authenticated = True
            self._last_received = time.monotonic()
            self._heartbeat_stop = threading.Event()
            self._heartbeat_wake = threading.Event()
            self._heartbeat_ack_pending = False
            heartbeat_stop = self._heartbeat_stop
            heartbeat_wake = self._heartbeat_wake
        previous_stop.set()
        if previous_wake is not None:
            previous_wake.set()
        if previous is not None and previous is not conn:
            self._close_socket(previous)
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            args=(conn, generation, heartbeat_stop, heartbeat_wake),
            daemon=True,
        )
        self._heartbeat_thread.start()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            args=(conn, generation, heartbeat_stop),
            daemon=True,
        )
        self._watchdog_thread.start()
        return generation

    def _is_current(self, conn, generation):
        with self._state_lock:
            return self.sock is conn and self._generation == generation and self.connected

    def send_message(self, message):
        try:
            frame = _encode_message(message)
        except NetworkProtocolError as error:
            logger.error("Local network message was rejected (%s)", error_name(error))
            return False
        with self._state_lock:
            conn = self.sock
            generation = self._generation
            connected = self.connected
        if not connected or conn is None:
            return False
        try:
            with self._send_lock:
                if not self._is_current(conn, generation):
                    return False
                if len(frame) <= _WRITE_CHUNK_SIZE:
                    conn.sendall(frame)
                else:
                    view = memoryview(frame)
                    for offset in range(0, len(frame), _WRITE_CHUNK_SIZE):
                        if not self._is_current(conn, generation):
                            return False
                        conn.sendall(view[offset:offset + _WRITE_CHUNK_SIZE])
            return True
        except Exception as error:
            logger.error("Network send failed (%s)", error_name(error))
            self._disconnect_socket(conn, generation)
            return False

    def _touch_received(self, conn, generation):
        with self._state_lock:
            if self.sock is conn and self._generation == generation:
                self._last_received = time.monotonic()

    def _request_heartbeat_ack(self, conn, generation):
        if self._send_lock.acquire(blocking=False):
            try:
                if not self._is_current(conn, generation):
                    return
                conn.sendall(_encode_message({"type": "__conduit_heartbeat_ack__"}))
                return
            except Exception as error:
                logger.error("Network send failed (%s)", error_name(error))
                self._disconnect_socket(conn, generation)
                return
            finally:
                self._send_lock.release()
        with self._state_lock:
            if self.sock is not conn or self._generation != generation or not self.connected:
                return
            self._heartbeat_ack_pending = True
            wake = self._heartbeat_wake
        wake.set()

    def _receive_loop(self, conn, generation):
        try:
            touch = lambda: self._touch_received(conn, generation)
            while self._is_current(conn, generation):
                message = _read_message(conn, on_progress=touch)
                self._touch_received(conn, generation)
                event_type = message.get("type")
                if event_type == "__conduit_heartbeat__":
                    self._request_heartbeat_ack(conn, generation)
                    continue
                if event_type == "__conduit_heartbeat_ack__":
                    continue
                if isinstance(event_type, str) and event_type:
                    self.trigger_callbacks(event_type, message)
                else:
                    raise NetworkProtocolError("message type is missing")
        except (ConnectionError, OSError, ssl.SSLError, NetworkProtocolError) as error:
            if self._is_current(conn, generation):
                logger.info("Network receive closed (%s)", error_name(error))
        finally:
            self._disconnect_socket(conn, generation)

    def _heartbeat_loop(self, conn, generation, stop_event, wake_event=None):
        next_hb = time.monotonic() + self._heartbeat_interval
        while not stop_event.is_set():
            now = time.monotonic()
            wait_for = max(0.0, next_hb - now)
            if wake_event is not None:
                wake_event.wait(wait_for)
            elif stop_event.wait(wait_for):
                return
            if stop_event.is_set() or not self._is_current(conn, generation):
                return
            with self._state_lock:
                if wake_event is not None:
                    wake_event.clear()
                send_ack = self._heartbeat_ack_pending
                self._heartbeat_ack_pending = False
            if send_ack:
                if not self.send_message({"type": "__conduit_heartbeat_ack__"}):
                    return
            now = time.monotonic()
            if now >= next_hb:
                if not self.send_message({"type": "__conduit_heartbeat__"}):
                    return
                next_hb = time.monotonic() + self._heartbeat_interval

    def _watchdog_loop(self, conn, generation, stop_event):
        # Never send or acquire _send_lock here: a stalled TLS write must not
        # prevent shutdown from releasing the writer and notifying the UI.
        while not stop_event.wait(self._heartbeat_interval):
            with self._state_lock:
                if not (
                    self.sock is conn
                    and self._generation == generation
                    and self.connected
                ):
                    return
                last_received = self._last_received
            if time.monotonic() - last_received > self._heartbeat_timeout:
                logger.warning("Peer heartbeat timed out; closing connection")
                self._disconnect_socket(conn, generation)
                return

    def _disconnect_socket(self, conn, generation):
        with self._state_lock:
            if self.sock is not conn or self._generation != generation:
                self._close_socket(conn)
                return False
            was_connected = self.connected
            self.sock = None
            self.connected = False
            self.authenticated = False
            self._heartbeat_ack_pending = False
            self._heartbeat_stop.set()
            wake = getattr(self, "_heartbeat_wake", None)
        if wake is not None:
            wake.set()
        self._close_socket(conn)
        if was_connected:
            self.trigger_callbacks("disconnected", {})
        return True

    def disconnect(self):
        with self._state_lock:
            conn = self.sock
            generation = self._generation
        if conn is None:
            return False
        return self._disconnect_socket(conn, generation)

    @staticmethod
    def _close_socket(conn):
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass
        try:
            conn.close()
        except OSError:
            pass


class _ServerPeerConnection(NetworkNode):
    def __init__(
        self,
        owner,
        session_id,
        peer_identity,
        address,
        candidate_socket=None,
    ):
        super().__init__(
            heartbeat_interval=owner.heartbeat_interval,
            heartbeat_timeout=owner.heartbeat_timeout,
        )
        self.owner = owner
        self.session_id = session_id
        self.peer_identity = peer_identity
        self.address = address
        self._candidate_socket = candidate_socket
        self._candidate_close_requested = False

    def _attach_socket(self, conn):
        self._candidate_socket = None
        self._candidate_close_requested = False
        return super()._attach_socket(conn)

    def disconnect(self):
        disconnected = super().disconnect()
        candidate, self._candidate_socket = self._candidate_socket, None
        if candidate is not None:
            self._candidate_socket = candidate
            self._candidate_close_requested = True
            return True
        return disconnected

    def close_candidate_socket(self):
        candidate, self._candidate_socket = self._candidate_socket, None
        self._candidate_close_requested = False
        if candidate is None:
            return False
        self._close_socket(candidate)
        return True

    def trigger_callbacks(self, event_type, data):
        payload = dict(data)
        payload["session_id"] = self.session_id
        payload["peer_identity"] = self.peer_identity
        payload["addr"] = self.address
        self.owner._trigger_callbacks(event_type, payload)

    def _disconnect_socket(self, conn, generation):
        disconnected = super()._disconnect_socket(conn, generation)
        if disconnected:
            self.owner._connection_disconnected(self)
        return disconnected


class NetworkServer:
    _close_socket = staticmethod(NetworkNode._close_socket)

    def __init__(
        self,
        password,
        host="0.0.0.0",
        port=DEFAULT_BASE_PORT,
        *,
        role="control",
        coordinator=None,
        identity=None,
        handshake_timeout=8.0,
        auth_timeout=120.0,
        windows_name=None,
        machine_id=None,
        configured_network_verifier=None,
        signing_key_loader=None,
        auth_guard=None,
    ):
        if role not in {"control", "data"}:
            raise ValueError("network server role must be control or data")
        self.is_server = True
        self.password = password
        self.host = host
        self.port = port
        self.role = role
        self.coordinator = coordinator or SessionRegistry(password)
        self.identity = identity or load_identity()
        self.windows_name = windows_name or socket.gethostname()
        self.machine_id = machine_id or windows_machine_id()
        self.configured_network_verifier = configured_network_verifier
        self.signing_key_loader = signing_key_loader
        self.auth_guard = auth_guard if auth_guard is not None else PeerAuthGuard()
        self._knock_nonces = {}
        self._knock_lock = threading.Lock()
        self.handshake_timeout = float(handshake_timeout)
        self.auth_timeout = float(auth_timeout)
        self.heartbeat_interval = 2.0
        self.heartbeat_timeout = 30.0
        self.server_sock = None
        self.accept_thread = None
        self._running = False
        self._server_generation = 0
        self._candidate_slots = threading.BoundedSemaphore(16)
        self._candidate_lock = threading.Lock()
        self._candidate_sockets = set()
        self.callbacks = {}
        self.connections = {}
        self._connections_lock = threading.RLock()
        self._admission_lock = threading.Lock()
        self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ssl_context.load_cert_chain(
            certfile=self.identity.cert_path,
            keyfile=self.identity.key_path,
            password=self.identity.password,
        )

    @property
    def connected(self):
        with self._connections_lock:
            return any(connection.connected for connection in self.connections.values())

    @property
    def authenticated(self):
        return self.connected

    @property
    def session_id(self):
        with self._connections_lock:
            if len(self.connections) != 1:
                return None
            return next(iter(self.connections))

    @property
    def client_addr(self):
        with self._connections_lock:
            if len(self.connections) != 1:
                return None
            return next(iter(self.connections.values())).address

    def register_callback(self, event_type, callback):
        self.callbacks.setdefault(event_type, []).append(callback)

    def unregister_callback(self, event_type, callback):
        callbacks = self.callbacks.get(event_type)
        if not callbacks:
            return False
        try:
            callbacks.remove(callback)
            return True
        except ValueError:
            return False

    def _trigger_callbacks(self, event_type, data):
        for callback in tuple(self.callbacks.get(event_type, ())):
            try:
                callback(data)
            except Exception as error:
                logger.error(
                    "Network callback failed for event %s (%s)",
                    event_type,
                    error_name(error),
                )

    def send_message(self, message, session_id=None):
        with self._connections_lock:
            if session_id is None:
                if len(self.connections) != 1:
                    return False
                connection = next(iter(self.connections.values()))
            else:
                connection = self.connections.get(session_id)
        return False if connection is None else connection.send_message(message)

    def connection(self, session_id):
        with self._connections_lock:
            return self.connections.get(session_id)

    def disconnect(self, session_id=None):
        with self._connections_lock:
            if session_id is None:
                connections = tuple(self.connections.values())
            else:
                connection = self.connections.get(session_id)
                connections = () if connection is None else (connection,)
        disconnected = False
        for connection in connections:
            disconnected = connection.disconnect() or disconnected
        return disconnected

    def _connection_disconnected(self, connection):
        with self._connections_lock:
            if self.connections.get(connection.session_id) is connection:
                self.connections.pop(connection.session_id, None)

    def start(self):
        server_sock = None
        try:
            server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            configure_listener_socket(server_sock)
            server_sock.bind((self.host, self.port))
            server_sock.listen(8)
            server_sock.settimeout(0.2)
            self.server_sock = server_sock
            self.port = server_sock.getsockname()[1]
            self._running = True
            self._server_generation += 1
            self.accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
            self.accept_thread.start()
            logger.info(
                "[server][%s-lane] Listening for INCOMING TCP connections "
                "on %s:%d",
                self.role,
                self.host,
                self.port,
            )
            return True
        except Exception as error:
            if server_sock is not None:
                self._close_socket(server_sock)
            logger.error(
                "Failed to start %s server (%s)", self.role, error_name(error)
            )
            self.stop()
            return False

    def _accept_loop(self):
        while self._running:
            try:
                raw, address = self.server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            allowed, _reason, _rem = self.auth_guard.check_allowed(address[0])
            if not allowed:
                self._close_socket(raw)
                continue
            logger.info(
                "[server][%s-lane] INCOMING TCP candidate from %s:%d",
                self.role,
                address[0],
                address[1],
            )
            _configure_tcp_keepalive(raw)
            if not self._candidate_slots.acquire(blocking=False):
                self._close_socket(raw)
                continue
            with self._candidate_lock:
                self._candidate_sockets.add(raw)
            threading.Thread(
                target=self._candidate_worker,
                args=(raw, address, self._server_generation),
                daemon=True,
            ).start()

    def _candidate_worker(self, raw, address, server_generation):
        try:
            self._handle_candidate(raw, address, server_generation)
        finally:
            with self._candidate_lock:
                self._candidate_sockets.discard(raw)
            self._candidate_slots.release()

    def _handle_candidate(self, raw, address, server_generation=None):
        secure = None
        try:
            raw.settimeout(self.handshake_timeout)
            if not recv_and_verify_tcp_knock(
                raw,
                self.role,
                seen_nonces=self._knock_nonces,
                lock=self._knock_lock,
            ):
                self.auth_guard.record_probe_failure(address[0])
                self._close_socket(raw)
                return
            secure = self.ssl_context.wrap_socket(raw, server_side=True)
            with self._candidate_lock:
                self._candidate_sockets.discard(raw)
                self._candidate_sockets.add(secure)
            secure.settimeout(self.auth_timeout)
            request = _read_message(secure, MAX_AUTH_MESSAGE_SIZE)
            cn_verified = None
            if self.role == "control" and request.get("type") == "auth_cn_init":
                cn_verified = self._perform_server_cn_auth(secure, request)
            with self._admission_lock:
                if (
                    not self._running
                    or server_generation != self._server_generation
                ):
                    raise ConnectionError("server stopped during authentication")
                if self.role == "control":
                    if cn_verified is None and request.get("type") != "auth":
                        raise SessionAuthenticationError("control authentication is required")
                    connection = _ServerPeerConnection(
                        self,
                        None,
                        request.get("peer_identity"),
                        address,
                        candidate_socket=secure,
                    )
                    peer_mac = (
                        mac_for_ipv4(address[0])
                        or normalize_mac(request.get("mac_address"))
                    )
                    if cn_verified is not None:
                        cn_network, cn_member = cn_verified
                        offer = self.coordinator.admit_authenticated_control(
                            peer_identity=cn_member.machine_id,
                            windows_name=request.get("windows_name") or cn_member.windows_name,
                            peer_address=address[0],
                            peer_mac=peer_mac,
                            lane=connection,
                            auth_method="configured_network",
                            configured_network_id=cn_network.network_id,
                        )
                    else:
                        offer = self.coordinator.authenticate_control(
                            request.get("password"),
                            peer_identity=request.get("peer_identity"),
                            windows_name=request.get("windows_name"),
                            peer_address=address[0],
                            peer_mac=peer_mac,
                            lane=connection,
                        )
                    if offer.outcome is AdmissionOutcome.PENDING:
                        connection.session_id = offer.session_id
                        pending_message = {
                            "type": "auth_pending",
                            "candidate_id": offer.session_id,
                            "deadline": offer.deadline,
                            "color": offer.color,
                            "label": offer.label,
                            "windows_name": offer.windows_name,
                            "peer_identity": offer.peer_identity,
                        }
                        _write_message(secure, pending_message)
                        connection.trigger_callbacks(
                            "candidate_pending",
                            pending_message,
                        )
                        self._admission_lock.release()
                        try:
                            resolution = self.coordinator.wait_candidate_resolution(
                                offer.session_id,
                                self.coordinator.candidate_timeout + 0.25,
                            )
                        finally:
                            self._admission_lock.acquire()
                        if resolution is None:
                            self.coordinator.expire()
                            resolution = self.coordinator.take_candidate_resolution(
                                offer.session_id
                            )
                        if (
                            not self._running
                            or server_generation != self._server_generation
                        ):
                            connection.close_candidate_socket()
                            return
                        if (
                            resolution is None
                            or resolution.outcome is not AdmissionOutcome.ADMITTED
                        ):
                            try:
                                _write_message(
                                    secure,
                                    {
                                        "type": "auth_rejected",
                                        "reason": (
                                            "timeout"
                                            if resolution is not None
                                            and resolution.outcome
                                            is AdmissionOutcome.TIMED_OUT
                                            else "rejected"
                                        ),
                                    },
                                )
                            except Exception:
                                pass
                            connection.close_candidate_socket()
                            return
                        offer = resolution
                        connection.session_id = offer.session_id
                    elif offer.outcome is AdmissionOutcome.REJECTED:
                        _write_message(
                            secure,
                            {"type": "auth_rejected", "reason": "busy"},
                        )
                        self._close_socket(secure)
                        return
                    response = {
                        "type": "auth_success",
                        "session_id": offer.session_id,
                        "data_token": offer.data_token,
                        "file_token": offer.file_token,
                        "server_windows_name": self.windows_name,
                        "server_machine_id": self.machine_id,
                    }
                    try:
                        local_ip = secure.getsockname()[0]
                    except OSError:
                        local_ip = None
                    server_mac = local_mac_for_ip(local_ip) if is_lan_ipv4(local_ip) else None
                    if server_mac is not None:
                        response["server_mac_address"] = server_mac
                    if cn_verified is not None:
                        response["auth_method"] = "configured_network"
                        response["network_id"] = cn_verified[0].network_id
                    if getattr(offer, "slot", None) is not None:
                        response["slot"] = offer.slot
                    if getattr(offer, "color", None) is not None:
                        response["color"] = offer.color
                    if getattr(offer, "label", None) is not None:
                        response["label"] = offer.label
                    session_id = offer.session_id
                    connection.session_id = session_id
                if self.role != "control":
                    if request.get("type") != "lane_auth":
                        raise SessionAuthenticationError("lane authentication is required")
                    session_id = request.get("session_id")
                    connection = _ServerPeerConnection(
                        self,
                        session_id,
                        request.get("peer_identity"),
                        address,
                        candidate_socket=secure,
                    )
                    self.coordinator.bind_lane(
                        request.get("token"),
                        "data",
                        session_id,
                        peer_identity=request.get("peer_identity"),
                        peer_address=address[0],
                        lane=connection,
                    )
                    response = {"type": "auth_success", "session_id": session_id}
                self.auth_guard.record_success(address[0])
                _write_message(secure, response)
                secure.settimeout(None)
                generation = connection._attach_socket(secure)
                with self._connections_lock:
                    previous = self.connections.get(session_id)
                    self.connections[session_id] = connection
                if previous is not None:
                    previous.disconnect()
            logger.info(
                "[server][%s-lane] INCOMING connection authenticated from "
                "%s:%d (session %s)",
                self.role,
                address[0],
                address[1],
                str(session_id)[:8],
            )
            with self._candidate_lock:
                self._candidate_sockets.discard(secure)
            connection.trigger_callbacks("connected", {})
            connection.receive_thread = threading.Thread(
                target=connection._receive_loop,
                args=(secure, generation),
                daemon=True,
            )
            connection.receive_thread.start()
        except SessionAuthenticationError:
            action, _wait = self.auth_guard.record_auth_failure(address[0])
            if secure is not None:
                if action != "blocked":
                    try:
                        _write_message(secure, {"type": "auth_failure"})
                    except Exception:
                        pass
                self._close_socket(secure)
            else:
                self._close_socket(raw)
        except (ConnectionError, OSError, ssl.SSLError, NetworkProtocolError):
            if secure is not None:
                self._close_socket(secure)
            else:
                self._close_socket(raw)
        finally:
            with self._candidate_lock:
                self._candidate_sockets.discard(raw)
                if secure is not None:
                    self._candidate_sockets.discard(secure)

    def _perform_server_cn_auth(self, secure, request):
        from app.configured_networks import sign_auth_server, verify_auth_client

        verifier = self.configured_network_verifier
        key_loader = self.signing_key_loader
        if verifier is None or key_loader is None:
            raise SessionAuthenticationError("configured network authentication is unavailable")
        network_id = request.get("network_id")
        peer_identity = request.get("peer_identity")
        client_nonce = request.get("client_nonce")
        if (
            not isinstance(network_id, str)
            or not isinstance(peer_identity, str)
            or not isinstance(client_nonce, str)
        ):
            raise SessionAuthenticationError("configured network auth request is invalid")
        resolved = verifier(network_id, peer_identity)
        if resolved is None:
            raise SessionAuthenticationError("configured network member is not authorized")
        network, client_member = resolved
        if client_member.role != "client":
            raise SessionAuthenticationError("configured network peer role is invalid")
        server_member = network.server_member()
        if server_member.machine_id != self.machine_id:
            raise SessionAuthenticationError("configured network server identity mismatch")
        server_cert_fp = self.identity.fingerprint.lower()
        if not hmac.compare_digest(server_member.cert_fingerprint.lower(), server_cert_fp):
            raise SessionAuthenticationError("server certificate does not match configured network")
        try:
            private_key, _pub = key_loader()
            server_nonce = secrets.token_hex(16)
            server_sig = sign_auth_server(
                private_key,
                network_id=network.network_id,
                server_cert_fp=server_cert_fp,
                server_machine_id=self.machine_id,
                client_machine_id=client_member.machine_id,
                client_nonce=client_nonce,
                server_nonce=server_nonce,
            )
        except Exception as error:
            raise SessionAuthenticationError("configured network challenge failed") from error

        secure.settimeout(self.handshake_timeout)
        _write_message(secure, {
            "type": "auth_cn_challenge",
            "server_nonce": server_nonce,
            "server_sig": server_sig,
        })
        reply = _read_message(secure, MAX_AUTH_MESSAGE_SIZE)
        if reply.get("type") != "auth_cn_response":
            raise SessionAuthenticationError("configured network response missing")
        client_sig = reply.get("client_sig")
        if not verify_auth_client(
            client_member.public_key,
            client_sig,
            network_id=network.network_id,
            server_cert_fp=server_cert_fp,
            server_machine_id=self.machine_id,
            client_machine_id=client_member.machine_id,
            client_nonce=client_nonce,
            server_nonce=server_nonce,
        ):
            raise SessionAuthenticationError("configured network client signature invalid")
        secure.settimeout(self.auth_timeout)
        return network, client_member

    def stop(self):
        with self._admission_lock:
            self._running = False
            self._server_generation += 1
        with self._candidate_lock:
            candidates = tuple(self._candidate_sockets)
            self._candidate_sockets.clear()
        for candidate in candidates:
            self._close_socket(candidate)
        self.disconnect()
        server, self.server_sock = self.server_sock, None
        if server is not None:
            NetworkNode._close_socket(server)


class NetworkClient(NetworkNode):
    def __init__(
        self,
        password,
        *,
        role="control",
        trust_store=None,
        fingerprint_approval=None,
        expected_fingerprint=None,
        lane_token=None,
        session_id=None,
        connect_timeout=5.0,
        handshake_timeout=5.0,
        auth_timeout=8.0,
        approval_timeout=120.0,
        peer_identity=None,
        windows_name=None,
        expected_mac=None,
        preapproved_fingerprint=None,
        configured_network=None,
        configured_network_server_id=None,
        signing_key_loader=None,
    ):
        super().__init__()
        if role not in {"control", "data"}:
            raise ValueError("network client role must be control or data")
        self.is_server = False
        self.password = password
        self.role = role
        self.trust_store = trust_store or PeerTrustStore()
        self.fingerprint_approval = fingerprint_approval
        self.expected_fingerprint = expected_fingerprint
        self.lane_token = lane_token
        self.session_id = session_id
        self.connect_timeout = float(connect_timeout)
        self.handshake_timeout = float(handshake_timeout)
        self.auth_timeout = float(auth_timeout)
        self.approval_timeout = float(approval_timeout)
        self.peer_identity = peer_identity or windows_machine_id()
        self.windows_name = windows_name or socket.gethostname()
        self.expected_mac = normalize_mac(expected_mac) if expected_mac else None
        self.configured_network = configured_network
        self.configured_network_server_id = configured_network_server_id
        self.signing_key_loader = signing_key_loader
        if preapproved_fingerprint is not None:
            from app.role_swap import normalize_fingerprint

            normalized_fp = normalize_fingerprint(preapproved_fingerprint)
            if normalized_fp is None:
                raise ValueError("preapproved_fingerprint must contain 64 hexadecimal characters")
            self.preapproved_fingerprint = normalized_fp
        else:
            self.preapproved_fingerprint = None
        self.host = None
        self.port = None
        self.session_info = None
        self._pending_trust = None
        self._legacy_ip_peer_to_clear = None
        self.phase = ConnectionPhase.DISCONNECTED
        self.last_error = None

    def _set_phase(self, phase):
        with self._state_lock:
            self.phase = phase
        logger.info("[%s-lane] Phase changed to %s", self.role, phase.value if hasattr(phase, "value") else phase)

    def connect(self, host, port, callback):
        def worker():
            raw = None
            secure = None
            reported = False
            candidate_pending_seen = False

            def report(success, error):
                nonlocal reported
                if not reported and callback is not None:
                    reported = True
                    callback(success, error)

            try:
                max_attempts = 3 if self.role == "control" else 1
                for attempt in range(max_attempts):
                    try:
                        self.last_error = None
                        self._set_phase(ConnectionPhase.TLS_CANDIDATE)
                        self.host = host
                        self.port = int(port)
                        logger.info(
                            "[client][%s-lane] OUTGOING TCP connect to %s:%d",
                            self.role,
                            host,
                            self.port,
                        )
                        raw = socket.create_connection((host, port), timeout=self.connect_timeout)
                        _configure_tcp_keepalive(raw)
                        raw.settimeout(self.handshake_timeout)
                        try:
                            local_ip = raw.getsockname()[0]
                            remote_ip = raw.getpeername()[0]
                        except OSError:
                            local_ip = None
                            remote_ip = host
                        send_tcp_knock(raw, self.role)
                        secure = _tls_client_context().wrap_socket(raw, server_hostname=host)
                        certificate = secure.getpeercert(binary_form=True)
                        if not certificate:
                            raise ssl.SSLError("server did not provide a certificate")
                        fingerprint = hashlib.sha256(certificate).hexdigest()
                        logger.info("[%s-lane] TLS wrap successful; peer fingerprint %s", self.role, fingerprint[:12])
                        self._pending_trust = None
                        self._legacy_ip_peer_to_clear = None
                        cn_network = self.configured_network if self.role == "control" else None
                        cn_server_member = None
                        cn_client_nonce = None
                        cn_private_key = None
                        if self.role == "control" and cn_network is not None:
                            server_id = (
                                self.configured_network_server_id
                                or cn_network.server_member().machine_id
                            )
                            cn_server_member = cn_network.member_by_id(server_id)
                            if cn_server_member is None or cn_server_member.role != "server":
                                raise PeerIdentityChanged(
                                    "configured network server identity is invalid"
                                )
                            if not hmac.compare_digest(
                                cn_server_member.cert_fingerprint.lower(),
                                fingerprint.lower(),
                            ):
                                raise PeerIdentityChanged(
                                    "server identity does not match configured network"
                                )
                            local_member = cn_network.member_by_id(self.peer_identity)
                            if local_member is None or local_member.role != "client":
                                raise PeerIdentityChanged(
                                    "this PC is not enrolled as a client in this configured network"
                                )
                            if self.signing_key_loader is None:
                                from app.configured_networks import ConfiguredNetworkStore

                                cn_private_key, _pub = ConfiguredNetworkStore().load_or_create_signing_key()
                            else:
                                cn_private_key, _pub = self.signing_key_loader()
                            cn_client_nonce = secrets.token_hex(16)
                            request = {
                                "type": "auth_cn_init",
                                "network_id": cn_network.network_id,
                                "peer_identity": self.peer_identity,
                                "windows_name": self.windows_name,
                                "client_nonce": cn_client_nonce,
                            }
                            client_mac = local_mac_for_ip(local_ip) if is_lan_ipv4(local_ip) else None
                            if client_mac is not None:
                                request["mac_address"] = client_mac
                        elif self.role == "control":
                            observed_mac = mac_for_ipv4(remote_ip or host) or self.expected_mac
                            ip_peer = self.trust_store.peer_id(host, port)
                            mac_peer = (
                                self.trust_store.mac_peer_id(observed_mac, port)
                                if observed_mac is not None
                                else None
                            )
                            pinned_mac = (
                                self.trust_store.load(mac_peer)
                                if mac_peer is not None
                                else None
                            )
                            pinned_ip = self.trust_store.load(ip_peer)
                            if pinned_mac is not None:
                                if not hmac.compare_digest(pinned_mac, fingerprint):
                                    raise PeerIdentityChanged("server identity changed; re-pair is required")
                                if pinned_ip is not None:
                                    self._legacy_ip_peer_to_clear = ip_peer
                            elif pinned_ip is not None:
                                if not hmac.compare_digest(pinned_ip, fingerprint):
                                    raise PeerIdentityChanged("server identity changed; re-pair is required")
                                if mac_peer is not None:
                                    pending = PendingPeerTrust(self.trust_store, mac_peer, fingerprint)
                                    pending.approve()
                                    self._pending_trust = pending
                                    self._legacy_ip_peer_to_clear = ip_peer
                            else:
                                target_peer = mac_peer or ip_peer
                                pending = PendingPeerTrust(
                                    self.trust_store, target_peer, fingerprint
                                )
                                if self.preapproved_fingerprint is not None:
                                    if not hmac.compare_digest(
                                        self.preapproved_fingerprint, fingerprint
                                    ):
                                        raise PeerIdentityChanged(
                                            "server identity did not match role swap peer"
                                        )
                                    pending.approve()
                                    self._pending_trust = pending
                                else:
                                    self._set_phase(ConnectionPhase.AWAITING_APPROVAL)
                                    if self.fingerprint_approval is None:
                                        raise PairingRequired("first connection requires pairing approval")
                                    if not self._request_pairing_approval(fingerprint, ip_peer):
                                        pending.decline()
                                        raise PairingDeclined("Pairing was declined.")
                                    pending.approve()
                                    self._pending_trust = pending
                            request = {
                                "type": "auth",
                                "password": self.password,
                                "peer_identity": self.peer_identity,
                                "windows_name": self.windows_name,
                            }
                            client_mac = local_mac_for_ip(local_ip) if is_lan_ipv4(local_ip) else None
                            if client_mac is not None:
                                request["mac_address"] = client_mac
                        else:
                            if not self.expected_fingerprint or not hmac.compare_digest(
                                fingerprint, self.expected_fingerprint.lower()
                            ):
                                raise PeerIdentityChanged("secondary lane certificate does not match control")
                            request = {
                                "type": "lane_auth",
                                "token": self.lane_token,
                                "session_id": self.session_id,
                                "peer_identity": self.peer_identity,
                            }
                        self._set_phase(ConnectionPhase.AUTHENTICATING)
                        secure.settimeout(self.auth_timeout)
                        _write_message(secure, request)
                        response = _read_message(secure)
                        if cn_network is not None:
                            from app.configured_networks import sign_auth_client, verify_auth_server

                            if response.get("type") == "auth_failure":
                                raise PeerIdentityChanged(
                                    "Configured network authentication was rejected."
                                )
                            if response.get("type") != "auth_cn_challenge":
                                raise SessionAuthenticationError(
                                    "configured network challenge missing"
                                )
                            server_nonce = response.get("server_nonce")
                            server_sig = response.get("server_sig")
                            if not verify_auth_server(
                                cn_server_member.public_key,
                                server_sig,
                                network_id=cn_network.network_id,
                                server_cert_fp=fingerprint,
                                server_machine_id=cn_server_member.machine_id,
                                client_machine_id=self.peer_identity,
                                client_nonce=cn_client_nonce,
                                server_nonce=server_nonce,
                            ):
                                raise PeerIdentityChanged(
                                    "server signature could not be verified for configured network"
                                )
                            client_sig = sign_auth_client(
                                cn_private_key,
                                network_id=cn_network.network_id,
                                server_cert_fp=fingerprint,
                                server_machine_id=cn_server_member.machine_id,
                                client_machine_id=self.peer_identity,
                                client_nonce=cn_client_nonce,
                                server_nonce=server_nonce,
                            )
                            _write_message(secure, {
                                "type": "auth_cn_response",
                                "client_sig": client_sig,
                            })
                            response = _read_message(secure)
                        if response.get("type") == "auth_pending":
                            candidate_pending_seen = True
                            self.trigger_callbacks("candidate_pending", response)
                            secure.settimeout(max(self.auth_timeout, 16.0))
                            response = _read_message(secure)
                            if response.get("type") == "auth_rejected":
                                self.trigger_callbacks("candidate_closed", response)
                                raise ServerAtCapacity(
                                    "The Server already has two Clients. The connection was not accepted."
                                )
                        if response.get("type") == "auth_failure":
                            if cn_network is not None:
                                raise PeerIdentityChanged(
                                    "Configured network authentication was rejected."
                                )
                            if self.role == "control":
                                raise IncorrectPassword(
                                    "Incorrect password. Check the password shown on the server and try again."
                                )
                            raise SecureLaneAuthenticationFailed(
                                "The secure session could not be completed. Reconnect and try again."
                            )
                        if response.get("type") != "auth_success":
                            raise SessionAuthenticationError("authentication was not acknowledged")
                        if candidate_pending_seen:
                            self.trigger_callbacks("candidate_admitted", response)
                        break
                    except (SessionAuthenticationError, IncorrectPassword, PairingDeclined, PeerIdentityChanged):
                        raise
                    except (ConnectionError, OSError, ssl.SSLError) as err:
                        if raw is not None:
                            self._close_socket(raw)
                        if secure is not None:
                            self._close_socket(secure)
                        raw = None
                        secure = None
                        if (
                            attempt < max_attempts - 1
                            and self.role == "control"
                            and not candidate_pending_seen
                        ):
                            retry_delay = 0.5 if attempt == 0 else 1.0
                            logger.warning(
                                "[%s-lane] Connection attempt %d failed (%s); retrying in %.1fs...",
                                self.role,
                                attempt + 1,
                                err,
                                retry_delay,
                            )
                            time.sleep(retry_delay)
                            continue
                        raise

                if self.role == "control":
                    required = ("session_id", "data_token", "file_token")
                    if not all(isinstance(response.get(key), str) for key in required):
                        raise NetworkProtocolError("control session offer is incomplete")
                    self.session_info = {key: response[key] for key in required}
                    slot = response.get("slot")
                    if type(slot) is int and 1 <= slot <= len(CLIENT_SLOT_COLORS):
                        self.session_info["slot"] = slot
                    elif response.get("color") in CLIENT_SLOT_COLORS:
                        # Older servers send only the assigned slot color.
                        self.session_info["slot"] = CLIENT_SLOT_COLORS.index(response["color"]) + 1
                    server_ip = host
                    try:
                        server_ip = secure.getpeername()[0]
                    except OSError:
                        pass
                    self.session_info["server_ip"] = server_ip
                    self.session_info["server_fingerprint"] = fingerprint.lower()
                    server_windows_name = response.get("server_windows_name")
                    if isinstance(server_windows_name, str) and server_windows_name.strip():
                        self.session_info["server_windows_name"] = server_windows_name.strip()
                    server_machine_id = response.get("server_machine_id")
                    if isinstance(server_machine_id, str) and server_machine_id.strip():
                        self.session_info["server_machine_id"] = server_machine_id.strip()
                    if is_lan_ipv4(server_ip):
                        server_mac = (
                            mac_for_ipv4(server_ip)
                            or normalize_mac(response.get("server_mac_address"))
                            or self.expected_mac
                        )
                    else:
                        server_mac = mac_for_ipv4(server_ip) or self.expected_mac
                    if server_mac is not None:
                        self.session_info["server_mac_address"] = server_mac
                    if response.get("auth_method") == "configured_network":
                        self.session_info["auth_method"] = "configured_network"
                    if isinstance(response.get("network_id"), str) and response.get("network_id"):
                        self.session_info["network_id"] = response["network_id"]

                    if self._pending_trust is not None:
                        if server_mac is not None:
                            mac_peer = self.trust_store.mac_peer_id(server_mac, port)
                            self._pending_trust.peer = mac_peer
                            self._pending_trust.extra_peers = []
                        self._pending_trust.authenticated()
                    elif cn_network is None and server_mac is not None:
                        mac_peer = self.trust_store.mac_peer_id(server_mac, port)
                        existing_mac_fp = self.trust_store.load(mac_peer)
                        if existing_mac_fp is None:
                            pending = PendingPeerTrust(self.trust_store, mac_peer, fingerprint)
                            pending.approve()
                            pending.authenticated()
                            self._pending_trust = pending
                            self._legacy_ip_peer_to_clear = self.trust_store.peer_id(host, port)
                        elif not hmac.compare_digest(existing_mac_fp, fingerprint):
                            raise PeerIdentityChanged("server identity changed; re-pair is required")
                        else:
                            self._legacy_ip_peer_to_clear = self.trust_store.peer_id(host, port)
                    self._set_phase(ConnectionPhase.BINDING_LANES)
                else:
                    self._set_phase(ConnectionPhase.CONNECTED)
                secure.settimeout(None)
                generation = self._attach_socket(secure)
                logger.info(
                    "[client][%s-lane] OUTGOING connection authenticated "
                    "and bound to session",
                    self.role,
                )
                self.trigger_callbacks("connected", {"host": host, "session_id": response.get("session_id")})
                self.receive_thread = threading.Thread(
                    target=self._receive_loop,
                    args=(secure, generation),
                    daemon=True,
                )
                self.receive_thread.start()
                report(True, None)
            except Exception as raw_error:
                logger.error(
                    "[%s-lane] Failed during phase %s (%s)",
                    self.role, getattr(self, 'phase', 'UNKNOWN'),
                    error_name(raw_error),
                )
                error = _actionable_connection_error(raw_error, self.role)
                self.last_error = error
                self._pending_trust = None
                self._set_phase(ConnectionPhase.FAILED)
                if secure is not None:
                    self._close_socket(secure)
                elif raw is not None:
                    self._close_socket(raw)
                report(False, public_error_message(error, "connection failed"))

        threading.Thread(target=worker, daemon=True).start()

    def _request_pairing_approval(self, fingerprint, peer):
        result = []
        errors = []
        finished = threading.Event()

        def approve():
            try:
                result.append(bool(self.fingerprint_approval(fingerprint, peer)))
            except Exception as error:
                errors.append(error)
            finally:
                finished.set()

        threading.Thread(target=approve, daemon=True).start()
        if not finished.wait(self.approval_timeout):
            raise PairingTimeout("Pairing approval timed out. Try again.")
        if errors:
            raise errors[0]
        return result[0] if result else False

    def commit_peer_trust(self):
        with self._state_lock:
            if not (
                self.role == "control" and self.authenticated
                and self.connected and self.sock is not None
            ):
                return False
            pending = self._pending_trust
            legacy_ip_peer = getattr(self, "_legacy_ip_peer_to_clear", None)
            if pending is None:
                self._legacy_ip_peer_to_clear = None
                if legacy_ip_peer is not None:
                    self.trust_store.clear(legacy_ip_peer)
                self.phase = ConnectionPhase.CONNECTED
                return False
            pending.lanes_bound()
            committed = pending.commit_if_ready()
            if committed:
                self._pending_trust = None
                self._legacy_ip_peer_to_clear = None
                if legacy_ip_peer is not None:
                    self.trust_store.clear(legacy_ip_peer)
                self.phase = ConnectionPhase.CONNECTED
            return committed

    def disconnect(self, preserve_failure=False, error=None):
        disconnected = super().disconnect()
        with self._state_lock:
            self._pending_trust = None
            self._legacy_ip_peer_to_clear = None
            if preserve_failure:
                if error is not None:
                    self.last_error = error
                self.phase = ConnectionPhase.FAILED
            else:
                self.phase = ConnectionPhase.DISCONNECTED
        return disconnected

    def _disconnect_socket(self, conn, generation):
        disconnected = super()._disconnect_socket(conn, generation)
        if disconnected:
            with self._state_lock:
                self._pending_trust = None
                self._legacy_ip_peer_to_clear = None
                if self.phase is not ConnectionPhase.FAILED:
                    self.phase = ConnectionPhase.DISCONNECTED
        return disconnected
