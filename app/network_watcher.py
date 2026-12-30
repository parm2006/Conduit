"""Zero-spam UDP presence engine and headless watcher for Configured Networks.

On startup, network-interface change, or wake-from-sleep, each machine sends one
short authenticated burst (5 packets over ~7.0s) and then stops broadcasting,
passively listening on UDP ``port + 3`` until a verified peer arrives.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
import select
import socket
import threading
import time

from app.configured_networks import (
    COOLDOWN_AFTER_MANUAL_STOP_SECONDS,
    ConfiguredNetworkStore,
    MAX_PACKET_BYTES,
    build_announce_packet,
    build_challenge_packet,
    build_confirm_packet,
    verify_announce_packet,
    verify_challenge_packet,
    verify_confirm_packet,
)
from app.machine_identity import windows_machine_id
from app.machine_network import _default_local_lan_ip, _local_ipv4_adapters, is_lan_ipv4
from app.safe_errors import error_name

logger = logging.getLogger(__name__)

BURST_OFFSETS_SECONDS = (0.0, 0.5, 1.5, 3.5, 7.0)
DISCOVER_OFFSETS_SECONDS = (0.0, 0.5, 1.2)
CHALLENGE_TTL_SECONDS = 10.0
SEEN_NONCE_TTL_SECONDS = 30.0
MAX_TRACKED_NONCES = 512
MAX_PENDING_CHALLENGES = 256
SLEEP_GAP_THRESHOLD_SECONDS = 15.0
ADDR_CHANGE_DEBOUNCE_SECONDS = 0.75
SLEEP_POLL_INTERVAL_SECONDS = 5.0


def _query_unbiased_interrupt_seconds() -> float | None:
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = kernel32.QueryUnbiasedInterruptTime
        fn.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
        fn.restype = wintypes.BOOL
        value = ctypes.c_ulonglong(0)
        if fn(ctypes.byref(value)):
            return value.value / 10_000_000.0
    except (AttributeError, OSError):
        pass
    return None


def _is_allowed_sender(sender_ip: str, allow_loopback: bool) -> bool:
    if is_lan_ipv4(sender_ip):
        return True
    return bool(allow_loopback and sender_ip == "127.0.0.1")


def _broadcast_destinations_for_host(target_host: str, target_port: int):
    if target_host != "255.255.255.255":
        return [(None, [(target_host, target_port)])]
    results = []
    seen_ifaces = set()
    for adapter in _local_ipv4_adapters():
        iface_ip = adapter.get("ip")
        bcast_ip = adapter.get("broadcast")
        if not iface_ip or iface_ip in seen_ifaces:
            continue
        seen_ifaces.add(iface_ip)
        dests = [("255.255.255.255", target_port)]
        if bcast_ip and bcast_ip != "255.255.255.255":
            dests.insert(0, (bcast_ip, target_port))
        results.append((iface_ip, dests))
    if not results:
        results.append((_default_local_lan_ip(), [("255.255.255.255", target_port)]))
    return results


def _prune_map(mapping: dict, now: float, ttl: float, max_entries: int):
    expired = [key for key, value in mapping.items() if now - value[0] > ttl]
    for key in expired:
        mapping.pop(key, None)
    if len(mapping) > max_entries:
        overflow = sorted(mapping.items(), key=lambda item: item[1][0])[: len(mapping) - max_entries]
        for key, _ in overflow:
            mapping.pop(key, None)


class ConfiguredNetworkPresenceEngine:
    """Passive listener + bounded arrival burst engine using mutual Ed25519 verification."""

    def __init__(
        self,
        store: ConfiguredNetworkStore | None = None,
        *,
        local_machine_id: str | None = None,
        on_peer_verified=None,
        on_system_event=None,
        bind_host: str = "0.0.0.0",
        bind_port_override: int | None = None,
        peer_port_override: int | None = None,
        target_host: str = "255.255.255.255",
        allow_loopback: bool = False,
        enable_system_monitors: bool = True,
        burst_offsets=BURST_OFFSETS_SECONDS,
        clock=time.monotonic,
        wall_clock=time.time,
    ):
        self.store = store or ConfiguredNetworkStore()
        self.local_machine_id = local_machine_id or windows_machine_id()
        self.on_peer_verified = on_peer_verified
        self._on_system_event = on_system_event
        self.bind_host = bind_host
        self.bind_port_override = bind_port_override
        self.peer_port_override = peer_port_override
        self.target_host = target_host
        self.allow_loopback = bool(allow_loopback)
        self.enable_system_monitors = bool(enable_system_monitors)
        self.burst_offsets = tuple(float(x) for x in burst_offsets)
        self._clock = clock
        self._wall_clock = wall_clock

        self._lock = threading.RLock()
        self._running = False
        self._monitors_running = False
        self._stop_event = threading.Event()
        self._sockets: dict[int, socket.socket] = {}
        self._listen_thread: threading.Thread | None = None
        self._burst_threads: list[threading.Thread] = []
        self._burst_generation = 0
        self._cancelled_burst_networks: set[str] = set()
        self._sleep_thread: threading.Thread | None = None
        self._addr_thread: threading.Thread | None = None
        self._addr_stop_handle = None

        self._seen_announce_nonces: dict[tuple[str, str], tuple[float]] = {}
        self._outgoing_announces: dict[str, tuple[float, object]] = {}
        self._pending_challenges: dict[str, tuple[float, object, object]] = {}
        self._server_confirmed_peers: dict[tuple[str, str], tuple[float]] = {}
        self._server_confirmed_by_network: dict[str, set[str]] = {}
        self._cooldown_until: dict[str, float] = {}
        self._last_addr_burst = 0.0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def _enabled_networks(
        self,
        *,
        network_ids=None,
        port=None,
        include_disabled=False,
        respect_manual_disconnect=True,
    ):
        networks = []
        allowed_ids = set(network_ids) if network_ids is not None else None
        for net in self.store.load_networks():
            if not include_disabled and not net.auto_connect:
                continue
            if net.member_by_id(self.local_machine_id) is None:
                continue
            if allowed_ids is not None and net.network_id not in allowed_ids:
                continue
            if port is not None and net.port != port:
                continue
            if respect_manual_disconnect and not include_disabled and self.store.is_manually_disconnected(net.network_id):
                continue
            networks.append(net)
        return networks

    def _udp_port_for_network(self, network) -> int:
        if self.bind_port_override is not None:
            return int(self.bind_port_override)
        return int(network.port) + 3

    def _target_udp_port_for_network(self, network) -> int:
        if self.peer_port_override is not None:
            return int(self.peer_port_override)
        return int(network.port) + 3

    def suppress_network(self, network_id: str, seconds: float = COOLDOWN_AFTER_MANUAL_STOP_SECONDS):
        if not isinstance(network_id, str) or not network_id.strip():
            return
        until = self._clock() + max(0.0, float(seconds))
        with self._lock:
            self._cooldown_until[network_id.strip().lower()] = max(
                self._cooldown_until.get(network_id.strip().lower(), 0.0),
                until,
            )

    def start(self, *, send_initial_burst: bool = True, reason: str = "startup") -> bool:
        # Bind ports even when networks are manually disconnected so NotifyAddrChange
        # and sleep-wake monitors stay active to automatically re-arm on the next join.
        networks = self._enabled_networks(respect_manual_disconnect=False)
        with self._lock:
            if self._running:
                return True
            self._stop_event.clear()
            self._running = True
            self._cancelled_burst_networks.clear()
            ports = sorted({self._udp_port_for_network(net) for net in networks})
            bound_any = False
            for udp_port in ports:
                sock = self._bind_udp(udp_port)
                if sock is not None:
                    self._sockets[udp_port] = sock
                    bound_any = True
            if not ports:
                self._running = False
                return False
            if not bound_any:
                self._running = False
                return False
            self._listen_thread = threading.Thread(
                target=self._listen_loop,
                name="conduit-cn-listen",
                daemon=True,
            )
            self._listen_thread.start()
            if self.enable_system_monitors and os.name == "nt":
                self._start_system_monitors_locked()
        logger.info(
            "Configured-network presence listening on UDP ports=%s (reason=%s, burst=%s)",
            ports,
            reason,
            bool(send_initial_burst),
        )
        if send_initial_burst:
            self.trigger_announce_burst(reason=reason)
        return True

    def start_system_monitors_only(self, on_event) -> bool:
        """Start NotifyAddrChange and sleep monitors without binding any UDP socket."""
        with self._lock:
            self._on_system_event = on_event
            if os.name != "nt":
                return False
            if self._monitors_running:
                return True
            if not self._running:
                self._stop_event.clear()
            self._start_system_monitors_locked()
            return True

    def stop_system_monitors(self):
        with self._lock:
            self._monitors_running = False
            if not self._running:
                self._stop_event.set()
            sleep_thread = self._sleep_thread
            self._sleep_thread = None
            addr_thread = self._addr_thread
            self._addr_thread = None
            addr_stop_handle = self._addr_stop_handle
            self._addr_stop_handle = None
        if addr_stop_handle is not None and os.name == "nt":
            try:
                ctypes.WinDLL("kernel32", use_last_error=True).SetEvent(addr_stop_handle)
            except Exception:
                pass
        current = threading.current_thread()
        for thread in (sleep_thread, addr_thread):
            if thread is not None and thread is not current:
                thread.join(timeout=1.0)
        if addr_stop_handle is not None and os.name == "nt":
            try:
                ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(addr_stop_handle)
            except Exception:
                pass

    def stop(self):
        with self._lock:
            if (
                not self._running
                and not self._monitors_running
                and not self._sockets
                and not self._burst_threads
            ):
                return
            self._running = False
            self._monitors_running = False
            self._stop_event.set()
            sockets = list(self._sockets.values())
            self._sockets.clear()
            listen_thread = self._listen_thread
            self._listen_thread = None
            burst_threads = list(self._burst_threads)
            self._burst_threads.clear()
            sleep_thread = self._sleep_thread
            self._sleep_thread = None
            addr_thread = self._addr_thread
            self._addr_thread = None
            addr_stop_handle = self._addr_stop_handle
            self._addr_stop_handle = None
        if addr_stop_handle is not None and os.name == "nt":
            try:
                ctypes.WinDLL("kernel32", use_last_error=True).SetEvent(addr_stop_handle)
            except Exception:
                pass
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
        current = threading.current_thread()
        for thread in (listen_thread, sleep_thread, addr_thread, *burst_threads):
            if thread is not None and thread is not current:
                thread.join(timeout=1.0)
        if addr_stop_handle is not None and os.name == "nt":
            try:
                ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(addr_stop_handle)
            except Exception:
                pass

    def _bind_udp(self, udp_port: int) -> socket.socket | None:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind((self.bind_host, udp_port))
            sock.setblocking(False)
            return sock
        except OSError as error:
            logger.debug("Configured-network listener could not bind UDP %s:%d (%s)", self.bind_host, udp_port, error)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            return None

    def _listen_loop(self):
        while not self._stop_event.is_set():
            with self._lock:
                if not self._running:
                    return
                sock_items = list(self._sockets.items())
            if not sock_items:
                return
            sockets = [s for _, s in sock_items]
            try:
                readable, _, _ = select.select(sockets, [], [], 0.25)
            except (OSError, ValueError):
                return
            for ready_sock in readable:
                while not self._stop_event.is_set():
                    try:
                        data, sender = ready_sock.recvfrom(MAX_PACKET_BYTES + 1)
                    except (BlockingIOError, socket.timeout):
                        break
                    except OSError:
                        break
                    if not data or len(data) > MAX_PACKET_BYTES:
                        continue

                    def _reply(payload, addr, _s=ready_sock):
                        try:
                            _s.sendto(payload, addr)
                        except OSError:
                            pass

                    self.handle_datagram(data, sender, reply_send=_reply, server_ready=False)

    def _broadcast_destinations(self, target_port: int):
        return _broadcast_destinations_for_host(self.target_host, target_port)

    def _wait_interruptible(self, seconds: float, stop_event: threading.Event | None) -> bool:
        if seconds <= 0.0:
            return self._stop_event.is_set() or (stop_event is not None and stop_event.is_set())
        if stop_event is None or stop_event is self._stop_event:
            return self._stop_event.wait(seconds)
        deadline = self._clock() + seconds
        while True:
            if self._stop_event.is_set() or stop_event.is_set():
                return True
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                return False
            if stop_event.wait(min(remaining, 0.1)):
                return True

    def _send_announce_once(self, network):
        now = self._clock()
        with self._lock:
            if not self._running or network.network_id in self._cancelled_burst_networks:
                return False
            if now < self._cooldown_until.get(network.network_id, 0.0):
                return False
            sock = self._sockets.get(self._udp_port_for_network(network))
        if sock is None:
            return False
        packet, nonce = build_announce_packet(network, self.local_machine_id)
        with self._lock:
            _prune_map(self._outgoing_announces, now, CHALLENGE_TTL_SECONDS, MAX_PENDING_CHALLENGES)
            self._outgoing_announces[nonce] = (now, network)
        target_port = self._target_udp_port_for_network(network)
        for _iface_ip, dests in self._broadcast_destinations(target_port):
            for dest in dests:
                try:
                    sock.sendto(packet, dest)
                except OSError:
                    pass
        return True

    def trigger_announce_burst(self, reason: str = "manual"):
        networks = self._enabled_networks(respect_manual_disconnect=True)
        if not networks:
            return False
        with self._lock:
            if not self._running:
                return False
            self._burst_generation += 1
            generation = self._burst_generation
            self._cancelled_burst_networks.clear()

        def _burst():
            logger.info("Sending configured-network arrival burst (reason=%s, count=%d)", reason, len(networks))
            start_time = self._clock()
            for offset in self.burst_offsets:
                wait = max(0.0, (start_time + offset) - self._clock())
                if wait > 0.0 and self._stop_event.wait(wait):
                    return
                with self._lock:
                    if not self._running or self._burst_generation != generation:
                        return
                for net in networks:
                    if self._stop_event.is_set():
                        return
                    self._send_announce_once(net)

        thread = threading.Thread(target=_burst, name=f"conduit-cn-burst-{reason}", daemon=True)
        with self._lock:
            self._burst_threads = [t for t in self._burst_threads if t.is_alive()]
            self._burst_threads.append(thread)
        thread.start()
        return True

    def trigger_external_announce_burst(
        self,
        networks,
        send_fn,
        *,
        reason: str = "server_start",
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Broadcast encrypted announces via an external UDP socket (e.g., running Server)."""
        target_networks = list(networks or ())
        if not target_networks or not callable(send_fn):
            return False
        with self._lock:
            self._stop_event.clear()
            self._burst_generation += 1
            generation = self._burst_generation
            self._cancelled_burst_networks.clear()
            self._server_confirmed_by_network.clear()

        def _burst():
            logger.info(
                "Server sending configured-network announce burst (reason=%s, count=%d)",
                reason,
                len(target_networks),
            )
            start_time = self._clock()
            for offset in self.burst_offsets:
                wait = max(0.0, (start_time + offset) - self._clock())
                if self._wait_interruptible(wait, stop_event):
                    return
                with self._lock:
                    if self._burst_generation != generation:
                        return
                for net in target_networks:
                    if self._stop_event.is_set() or (stop_event is not None and stop_event.is_set()):
                        return
                    with self._lock:
                        if net.network_id in self._cancelled_burst_networks:
                            continue
                    packet, nonce = build_announce_packet(net, self.local_machine_id)
                    now = self._clock()
                    with self._lock:
                        _prune_map(self._outgoing_announces, now, CHALLENGE_TTL_SECONDS, MAX_PENDING_CHALLENGES)
                        self._outgoing_announces[nonce] = (now, net)
                    target_port = self._target_udp_port_for_network(net)
                    for _iface_ip, dests in self._broadcast_destinations(target_port):
                        for dest in dests:
                            try:
                                send_fn(packet, dest)
                            except Exception:
                                pass

        thread = threading.Thread(target=_burst, name=f"conduit-cn-srv-burst-{reason}", daemon=True)
        with self._lock:
            self._burst_threads = [t for t in self._burst_threads if t.is_alive()]
            self._burst_threads.append(thread)
        thread.start()
        return True

    def _emit_verified(self, network, peer_member, peer_ip: str, *, peer_ready: bool):
        with self._lock:
            self._cancelled_burst_networks.add(network.network_id)
            self._cooldown_until[network.network_id] = max(
                self._cooldown_until.get(network.network_id, 0.0),
                self._clock() + 3.0,
            )
        logger.info(
            "Configured-network peer verified (network=%s, peer=%s, ip=%s, ready=%s)",
            network.network_id[:8],
            peer_member.role,
            peer_ip,
            bool(peer_ready),
        )
        callback = self.on_peer_verified
        if callable(callback):
            try:
                callback(network, peer_member, peer_ip, peer_ready=bool(peer_ready))
            except Exception as error:
                logger.error("Configured-network peer callback failed (%s)", error_name(error))

    def handle_datagram(
        self,
        data: bytes,
        sender_addr,
        *,
        reply_send,
        server_ready: bool = False,
        server_network_ids=None,
        include_disabled: bool = False,
    ) -> bool:
        if not data or len(data) > MAX_PACKET_BYTES:
            return False
        sender_ip = sender_addr[0]
        if not _is_allowed_sender(sender_ip, self.allow_loopback):
            return False
        now = self._clock()
        with self._lock:
            _prune_map(self._seen_announce_nonces, now, SEEN_NONCE_TTL_SECONDS, MAX_TRACKED_NONCES)
            _prune_map(self._outgoing_announces, now, CHALLENGE_TTL_SECONDS, MAX_PENDING_CHALLENGES)
            _prune_map(self._pending_challenges, now, CHALLENGE_TTL_SECONDS, MAX_PENDING_CHALLENGES)
            _prune_map(self._server_confirmed_peers, now, CHALLENGE_TTL_SECONDS, MAX_PENDING_CHALLENGES)

        networks = self._enabled_networks(
            network_ids=server_network_ids,
            include_disabled=include_disabled,
            respect_manual_disconnect=(not server_ready and not include_disabled),
        )
        if not networks:
            return False

        # Step 1: Incoming announce -> reply with signed challenge.
        matched_announce = verify_announce_packet(data, networks, self.local_machine_id)
        if matched_announce is not None:
            network, sender_member, peer_nonce = matched_announce
            with self._lock:
                if not server_ready and now < self._cooldown_until.get(network.network_id, 0.0):
                    return False
                nonce_key = (network.network_id, peer_nonce)
                if nonce_key in self._seen_announce_nonces:
                    return False
                self._seen_announce_nonces[nonce_key] = (now,)
            private_key, _pub = self.store.load_or_create_signing_key()
            challenge_pkt, challenge_nonce = build_challenge_packet(
                network,
                self.local_machine_id,
                private_key,
                peer_nonce=peer_nonce,
                ready=server_ready,
            )
            with self._lock:
                self._pending_challenges[challenge_nonce] = (now, network, sender_member, sender_ip)
            reply_send(challenge_pkt, sender_addr)
            return True

        # Step 2: Incoming challenge matching our announce -> verify signature, send confirm, notify verified.
        with self._lock:
            outgoing_snapshot = list(self._outgoing_announces.items())
        for outgoing_nonce, (_ts, network) in outgoing_snapshot:
            if server_network_ids is not None and network.network_id not in server_network_ids:
                continue
            verified_challenge = verify_challenge_packet(
                data,
                network,
                outgoing_nonce,
                self.local_machine_id,
            )
            if verified_challenge is None:
                continue
            peer_member, challenge_nonce, peer_ready = verified_challenge
            with self._lock:
                if server_ready:
                    confirm_key = (outgoing_nonce, peer_member.machine_id)
                    if confirm_key in self._server_confirmed_peers:
                        continue
                    self._server_confirmed_peers[confirm_key] = (now,)
                    confirmed = self._server_confirmed_by_network.setdefault(network.network_id, set())
                    confirmed.add(peer_member.machine_id)
                    if len(confirmed) >= len(network.client_members()):
                        self._cancelled_burst_networks.add(network.network_id)
                else:
                    if now < self._cooldown_until.get(network.network_id, 0.0):
                        return False
                    self._outgoing_announces.pop(outgoing_nonce, None)
            private_key, _pub = self.store.load_or_create_signing_key()
            confirm_pkt, _confirm_nonce = build_confirm_packet(
                network,
                self.local_machine_id,
                private_key,
                peer_nonce=challenge_nonce,
            )
            reply_send(confirm_pkt, sender_addr)
            if not server_ready:
                self._emit_verified(network, peer_member, sender_ip, peer_ready=peer_ready)
            return True

        # Step 3: Incoming confirm matching our challenge -> verify signature, notify verified.
        with self._lock:
            challenge_snapshot = list(self._pending_challenges.items())
        for challenge_nonce, (_ts, network, expected_member, expected_sender_ip) in challenge_snapshot:
            if server_network_ids is not None and network.network_id not in server_network_ids:
                continue
            if sender_ip != expected_sender_ip:
                continue
            if not verify_confirm_packet(data, network, challenge_nonce, expected_member):
                continue
            with self._lock:
                self._pending_challenges.pop(challenge_nonce, None)
                if not server_ready and now < self._cooldown_until.get(network.network_id, 0.0):
                    return False
            if not server_ready:
                if not include_disabled and self.store.is_manually_disconnected(network.network_id):
                    return False
                self._emit_verified(network, expected_member, sender_ip, peer_ready=False)
            return True

        return False

    def build_server_packet_handler(self, port: int, *, active_network_id: str | None = None):
        """Return an ``extra_packet_handler`` for ``LanDiscoveryResponder`` on a running Server."""
        server_port = int(port)

        def _handler(data, sender_addr, reply_send):
            allowed = None
            if active_network_id is not None:
                allowed = {active_network_id}
            else:
                candidates = self._enabled_networks(port=server_port)
                allowed = {
                    net.network_id
                    for net in candidates
                    if net.local_role(self.local_machine_id) == "server"
                }
            if not allowed:
                return
            self.handle_datagram(
                data,
                sender_addr,
                reply_send=reply_send,
                server_ready=True,
                server_network_ids=allowed,
                include_disabled=(active_network_id is not None),
            )

        return _handler

    def _start_system_monitors_locked(self):
        self._monitors_running = True
        self._sleep_thread = threading.Thread(
            target=self._sleep_monitor_loop,
            name="conduit-cn-sleep-monitor",
            daemon=True,
        )
        self._sleep_thread.start()
        self._addr_thread = threading.Thread(
            target=self._addr_change_loop,
            name="conduit-cn-addr-monitor",
            daemon=True,
        )
        self._addr_thread.start()

    def _dispatch_system_event(self, reason: str, *, clear_min_age: float = 0.0):
        try:
            self.store.clear_manual_disconnect(min_age_seconds=clear_min_age)
        except Exception:
            pass
        with self._lock:
            self._cooldown_until.clear()
        callback = self._on_system_event
        if callable(callback):
            try:
                callback(reason)
            except Exception as error:
                logger.debug("Configured-network system event handler failed (%s)", error_name(error))
            return
        self.trigger_announce_burst(reason=reason)

    def _sleep_monitor_loop(self):
        last_wall = self._wall_clock()
        last_unbiased = _query_unbiased_interrupt_seconds()
        while not self._stop_event.wait(SLEEP_POLL_INTERVAL_SECONDS):
            with self._lock:
                if not self._running and not self._monitors_running:
                    return
            now_wall = self._wall_clock()
            now_unbiased = _query_unbiased_interrupt_seconds()
            wall_delta = now_wall - last_wall
            if last_unbiased is not None and now_unbiased is not None:
                unbiased_delta = now_unbiased - last_unbiased
                if (wall_delta - unbiased_delta) > SLEEP_GAP_THRESHOLD_SECONDS:
                    logger.info("System wake detected; clearing manual disconnects and announcing.")
                    self._dispatch_system_event("wake")
            elif wall_delta > SLEEP_POLL_INTERVAL_SECONDS + SLEEP_GAP_THRESHOLD_SECONDS:
                logger.info("System wake detected; clearing manual disconnects and announcing.")
                self._dispatch_system_event("wake")
            last_wall = now_wall
            last_unbiased = now_unbiased

    def _addr_change_loop(self):
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
        except OSError:
            return

        class _Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        stop_event = kernel32.CreateEventW(None, True, False, None)
        change_event = kernel32.CreateEventW(None, True, False, None)
        if not stop_event or not change_event:
            if stop_event:
                kernel32.CloseHandle(stop_event)
            if change_event:
                kernel32.CloseHandle(change_event)
            return
        with self._lock:
            if not self._running and not self._monitors_running:
                kernel32.CloseHandle(stop_event)
                kernel32.CloseHandle(change_event)
                return
            self._addr_stop_handle = stop_event
        active_overlapped = None
        try:
            handles = (wintypes.HANDLE * 2)(stop_event, change_event)
            while not self._stop_event.is_set():
                kernel32.ResetEvent(change_event)
                overlapped = _Overlapped()
                overlapped.hEvent = change_event
                active_overlapped = overlapped
                notify_handle = wintypes.HANDLE()
                rc = iphlpapi.NotifyAddrChange(ctypes.byref(notify_handle), ctypes.byref(overlapped))
                if rc not in (0, 997):  # 997 = ERROR_IO_PENDING
                    active_overlapped = None
                    return
                wait_rc = kernel32.WaitForMultipleObjects(2, handles, False, 0xFFFFFFFF)
                if wait_rc == 0:
                    return
                active_overlapped = None
                if wait_rc != 1:
                    return
                if self._stop_event.wait(ADDR_CHANGE_DEBOUNCE_SECONDS):
                    return
                now = self._clock()
                with self._lock:
                    if now - self._last_addr_burst < ADDR_CHANGE_DEBOUNCE_SECONDS:
                        continue
                    self._last_addr_burst = now
                logger.info("Network interface change detected; clearing manual disconnects and announcing.")
                self._dispatch_system_event("addr_change", clear_min_age=1.5)
        except Exception as error:
            logger.debug("Address-change monitor exited (%s)", error_name(error))
        finally:
            if active_overlapped is not None:
                try:
                    iphlpapi.CancelIPChangeNotify(ctypes.byref(active_overlapped))
                except Exception:
                    pass
            kernel32.CloseHandle(change_event)


def discover_configured_network_server(
    store: ConfiguredNetworkStore,
    network,
    local_machine_id: str,
    *,
    timeout: float = 2.5,
    bind_host: str = "0.0.0.0",
    target_host: str = "255.255.255.255",
    peer_port_override: int | None = None,
    allow_loopback: bool = False,
) -> tuple[str | None, bool]:
    """Broadcast encrypted CN announces to locate a Server (and wake its watcher if closed)."""
    if network is None or network.local_role(local_machine_id) != "client":
        return None, False
    total_timeout = max(0.2, float(timeout))
    target_port = int(peer_port_override) if peer_port_override is not None else int(network.port) + 3
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((bind_host, 0))
        sock.setblocking(False)
        start = time.monotonic()
        deadline = start + total_timeout
        pending_offsets = [offset for offset in DISCOVER_OFFSETS_SECONDS if offset < total_timeout]
        if not pending_offsets:
            pending_offsets = [0.0]
        next_idx = 0
        announce_nonces: list[str] = []
        while True:
            now = time.monotonic()
            while next_idx < len(pending_offsets) and now >= start + pending_offsets[next_idx]:
                packet, nonce = build_announce_packet(network, local_machine_id)
                announce_nonces.append(nonce)
                for _iface_ip, dests in _broadcast_destinations_for_host(target_host, target_port):
                    for dest in dests:
                        try:
                            sock.sendto(packet, dest)
                        except OSError:
                            pass
                next_idx += 1
            if now >= deadline:
                return None, False
            wait_until = deadline
            if next_idx < len(pending_offsets):
                wait_until = min(wait_until, start + pending_offsets[next_idx])
            wait_slice = max(0.01, wait_until - time.monotonic())
            try:
                readable, _, _ = select.select([sock], [], [], wait_slice)
            except (OSError, ValueError):
                return None, False
            if not readable:
                continue
            while True:
                try:
                    data, sender_addr = sock.recvfrom(MAX_PACKET_BYTES + 1)
                except (BlockingIOError, socket.timeout):
                    break
                except OSError:
                    return None, False
                if not data or len(data) > MAX_PACKET_BYTES:
                    continue
                sender_ip = sender_addr[0]
                if not _is_allowed_sender(sender_ip, allow_loopback):
                    continue
                for nonce in announce_nonces:
                    verified = verify_challenge_packet(data, network, nonce, local_machine_id)
                    if verified is None:
                        continue
                    peer_member, challenge_nonce, peer_ready = verified
                    if peer_member.role != "server":
                        continue
                    private_key, _pub = store.load_or_create_signing_key()
                    confirm_pkt, _confirm_nonce = build_confirm_packet(
                        network,
                        local_machine_id,
                        private_key,
                        peer_nonce=challenge_nonce,
                    )
                    try:
                        sock.sendto(confirm_pkt, sender_addr)
                    except OSError:
                        pass
                    logger.info(
                        "Discovered configured-network server (ip=%s, ready=%s)",
                        sender_ip,
                        bool(peer_ready),
                    )
                    return sender_ip, bool(peer_ready)
    except OSError as error:
        logger.debug("Configured-network server discovery socket error (%s)", error_name(error))
        return None, False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def run_network_watcher(
    *,
    store: ConfiguredNetworkStore | None = None,
    local_machine_id: str | None = None,
    launch_gui=None,
    is_gui_running=None,
    stop_event: threading.Event | None = None,
    poll_interval: float = 1.0,
) -> int:
    """Run the single-instance headless Configured Networks background watcher."""
    from app.startup import (
        acquire_watcher_marker,
        is_conduit_running,
        launch_installed_conduit_task,
        release_watcher_marker,
    )

    marker, already_running = acquire_watcher_marker()
    if already_running:
        if marker is not None:
            release_watcher_marker(marker)
        return 0

    store = store or ConfiguredNetworkStore()
    local_id = local_machine_id or windows_machine_id()
    check_gui = is_gui_running or is_conduit_running
    starter = launch_gui or launch_installed_conduit_task
    stop = stop_event or threading.Event()
    triggered_event = threading.Event()
    trigger_holder = {"payload": None}

    def _on_verified(network, peer_member, peer_ip, *, peer_ready=False):
        role = network.local_role(local_id)
        if role is None:
            return
        if check_gui():
            return
        trigger_holder["payload"] = {
            "network_id": network.network_id,
            "role": role,
            "port": network.port,
            "peer_ip": peer_ip,
            "peer_machine_id": peer_member.machine_id,
        }
        triggered_event.set()

    engine = ConfiguredNetworkPresenceEngine(
        store=store,
        local_machine_id=local_id,
        on_peer_verified=_on_verified,
    )

    try:
        logger.info("Configured-network watcher started.")
        was_gui_running = bool(check_gui())
        if was_gui_running:
            logger.info("Conduit GUI already running; watcher yielding.")
        else:
            engine.start(send_initial_burst=True, reason="watcher_start")

        while not stop.is_set():
            if triggered_event.is_set():
                triggered_event.clear()
                payload = trigger_holder["payload"]
                trigger_holder["payload"] = None
                # Always release UDP port + 3 BEFORE launching Conduit GUI.
                engine.stop()
                if payload is not None and not check_gui():
                    logger.info(
                        "Launching Conduit GUI for configured network (role=%s, port=%s).",
                        payload.get("role"),
                        payload.get("port"),
                    )
                    try:
                        store.write_autostart_trigger(**payload)
                        starter()
                    except Exception as error:
                        logger.error("Failed to launch Conduit for configured network (%s)", error_name(error))
                    # Wait briefly for GUI mutex to appear so we stay yielded.
                    for _ in range(25):
                        if stop.wait(0.2) or check_gui():
                            break
                was_gui_running = bool(check_gui())
                continue

            gui_now = bool(check_gui())
            if gui_now:
                if engine.running:
                    logger.info("Conduit GUI running; watcher yielding UDP listener.")
                    engine.stop()
                was_gui_running = True
            elif was_gui_running:
                # GUI closed — resume passive listening immediately (no initial burst
                # so closing Conduit does not force an immediate reconnect loop).
                logger.info("Conduit GUI closed; watcher resuming passive listener.")
                engine.start(send_initial_burst=False, reason="gui_closed")
                was_gui_running = False
            elif not engine.running:
                engine.start(send_initial_burst=False, reason="retry_idle")

            stop.wait(poll_interval)
        return 0
    finally:
        engine.stop()
        if marker is not None:
            release_watcher_marker(marker)
