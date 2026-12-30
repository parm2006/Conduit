"""Wire-level stealth framing, opaque UDP envelopes, and per-IP auth guarding.

Design notes:
- Keep ``cryptography`` lazily imported inside the AES-GCM helpers so importing
  this module never slows down ``app.gui`` startup.
- TCP lanes send a 48-byte HMAC-SHA256 knock before ``ssl.wrap_socket`` so
  port scanners and non-Conduit clients receive zero bytes and never see the
  TLS certificate.
- UDP envelopes are sealed with AES-256-GCM so observers only see random bytes.
- ``PeerAuthGuard`` allows 10 free auth failures per source IP, then applies
  exponential backoff (2s, 4s, 8s, 16s, 32s), and hard-blocks the IP for 15
  minutes (or until Server restart) on the 16th failure. Invalid pre-TLS
  probes get their own tighter backoff and hard-block threshold.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import secrets
import threading
import time

KNOCK_NONCE_BYTES = 16
KNOCK_TAG_BYTES = 32
KNOCK_SIZE = KNOCK_NONCE_BYTES + KNOCK_TAG_BYTES
KNOCK_REPLAY_TTL_SECONDS = 120.0
MAX_KNOCK_NONCES = 1024

UDP_NONCE_BYTES = 12
UDP_TAG_BYTES = 16
UDP_ENVELOPE_OVERHEAD = UDP_NONCE_BYTES + UDP_TAG_BYTES

_CONDUIT_WIRE_SECRET = hashlib.sha256(
    b"conduit-stealth-wire-protocol-v1::9f3c7e2a8b1d4f60c5e9a0b3d7f1284e"
).digest()
CONDUIT_DISCOVERY_UDP_KEY = hashlib.sha256(
    _CONDUIT_WIRE_SECRET + b"|conduit-lan-discover-v1"
).digest()

FREE_AUTH_ATTEMPTS = 10
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_MAX_SECONDS = 32.0
HARD_BLOCK_AUTH_FAILURES = 16  # 10 free + 5 backoff strikes (2, 4, 8, 16, 32s) -> block on 16th
FREE_PROBE_FAILURES = 6
HARD_BLOCK_PROBE_FAILURES = 12
HARD_BLOCK_SECONDS = 900.0  # 15 minutes
FAILURE_WINDOW_SECONDS = 600.0
MAX_TRACKED_IPS = 512


def _knock_tag(role: str, nonce: bytes) -> bytes:
    message = b"conduit-tcp-knock-v1|" + role.encode("ascii") + b"|" + nonce
    return hmac.new(_CONDUIT_WIRE_SECRET, message, hashlib.sha256).digest()


def build_tcp_knock(role: str) -> bytes:
    """Build a 48-byte random-nonce HMAC knock bound to ``role``."""
    nonce = secrets.token_bytes(KNOCK_NONCE_BYTES)
    return nonce + _knock_tag(role, nonce)


def _prune_knock_nonces(seen_nonces: dict, now: float) -> None:
    cutoff = now - KNOCK_REPLAY_TTL_SECONDS
    expired = [key for key, ts in seen_nonces.items() if ts < cutoff]
    for key in expired:
        seen_nonces.pop(key, None)
    if len(seen_nonces) >= MAX_KNOCK_NONCES:
        oldest = sorted(seen_nonces.items(), key=lambda item: item[1])
        for key, _ts in oldest[: len(seen_nonces) - MAX_KNOCK_NONCES + 1]:
            seen_nonces.pop(key, None)


def verify_tcp_knock(
    data: bytes,
    role: str,
    *,
    seen_nonces: dict | None = None,
    lock: threading.Lock | None = None,
    now: float | None = None,
) -> bool:
    """Verify exact 48-byte role-bound knock and reject replays when tracked."""
    if not isinstance(data, (bytes, bytearray)) or len(data) != KNOCK_SIZE:
        return False
    raw = bytes(data)
    nonce = raw[:KNOCK_NONCE_BYTES]
    tag = raw[KNOCK_NONCE_BYTES:]
    expected = _knock_tag(role, nonce)
    if not hmac.compare_digest(tag, expected):
        return False
    if seen_nonces is None:
        return True
    current = time.monotonic() if now is None else float(now)
    if lock is not None:
        with lock:
            _prune_knock_nonces(seen_nonces, current)
            if nonce in seen_nonces:
                return False
            seen_nonces[nonce] = current
    else:
        _prune_knock_nonces(seen_nonces, current)
        if nonce in seen_nonces:
            return False
        seen_nonces[nonce] = current
    return True


def send_tcp_knock(sock, role: str) -> None:
    """Transmit the pre-TLS stealth knock on a connected raw TCP socket."""
    sock.sendall(build_tcp_knock(role))


def recv_and_verify_tcp_knock(
    sock,
    role: str,
    *,
    seen_nonces: dict | None = None,
    lock: threading.Lock | None = None,
) -> bool:
    """Read exactly 48 bytes without writing any reply; return True iff valid."""
    buf = bytearray()
    remaining = KNOCK_SIZE
    try:
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                return False
            buf.extend(chunk)
            remaining -= len(chunk)
    except OSError:
        return False
    return verify_tcp_knock(bytes(buf), role, seen_nonces=seen_nonces, lock=lock)


def seal_udp_packet(key_32: bytes, plaintext: bytes, *, aad: bytes = b"") -> bytes:
    """Encrypt ``plaintext`` into an opaque ``nonce(12) || ciphertext || tag(16)`` blob."""
    if not isinstance(key_32, (bytes, bytearray)) or len(key_32) != 32:
        raise ValueError("UDP envelope key must be 32 bytes")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(UDP_NONCE_BYTES)
    ciphertext = AESGCM(bytes(key_32)).encrypt(nonce, bytes(plaintext), bytes(aad))
    return nonce + ciphertext


def open_udp_packet(key_32: bytes, packet: bytes, *, aad: bytes = b"") -> bytes | None:
    """Decrypt an opaque AES-256-GCM UDP envelope, returning ``None`` on any failure."""
    if (
        not isinstance(key_32, (bytes, bytearray))
        or len(key_32) != 32
        or not isinstance(packet, (bytes, bytearray))
        or len(packet) < UDP_ENVELOPE_OVERHEAD
    ):
        return None
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = bytes(packet)
    nonce = raw[:UDP_NONCE_BYTES]
    ciphertext = raw[UDP_NONCE_BYTES:]
    try:
        return AESGCM(bytes(key_32)).decrypt(nonce, ciphertext, bytes(aad))
    except Exception:
        return None


@dataclass
class _IpState:
    auth_failures: int = 0
    probe_failures: int = 0
    last_failure: float = 0.0
    cooldown_until: float = 0.0
    blocked_until: float = 0.0
    block_notified: bool = False


class PeerAuthGuard:
    """Per-IP failure limiter with 10 free tries, exponential backoff, and hard IP block."""

    def __init__(
        self,
        *,
        free_attempts: int = FREE_AUTH_ATTEMPTS,
        hard_block_attempts: int = HARD_BLOCK_AUTH_FAILURES,
        free_probes: int = FREE_PROBE_FAILURES,
        hard_block_probes: int = HARD_BLOCK_PROBE_FAILURES,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        backoff_max: float = BACKOFF_MAX_SECONDS,
        block_seconds: float = HARD_BLOCK_SECONDS,
        window_seconds: float = FAILURE_WINDOW_SECONDS,
        clock=time.monotonic,
        on_ip_blocked=None,
    ):
        self.free_attempts = int(free_attempts)
        self.hard_block_attempts = int(hard_block_attempts)
        self.free_probes = int(free_probes)
        self.hard_block_probes = int(hard_block_probes)
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self.block_seconds = float(block_seconds)
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self.on_ip_blocked = on_ip_blocked
        self._lock = threading.Lock()
        self._states: dict[str, _IpState] = {}

    def _prune_locked(self, now: float) -> None:
        stale = [
            ip
            for ip, state in self._states.items()
            if (
                now >= state.blocked_until
                and now >= state.cooldown_until
                and (now - state.last_failure) > self.window_seconds
            )
        ]
        for ip in stale:
            self._states.pop(ip, None)
        if len(self._states) >= MAX_TRACKED_IPS:
            oldest = sorted(self._states.items(), key=lambda item: item[1].last_failure)
            for ip, _state in oldest[: len(self._states) - MAX_TRACKED_IPS + 1]:
                self._states.pop(ip, None)

    def _get_state_locked(self, ip: str, now: float) -> _IpState:
        state = self._states.get(ip)
        if state is None:
            self._prune_locked(now)
            state = _IpState(last_failure=now)
            self._states[ip] = state
            return state
        if now >= state.blocked_until and (now - state.last_failure) > self.window_seconds:
            state.auth_failures = 0
            state.probe_failures = 0
            state.cooldown_until = 0.0
            state.blocked_until = 0.0
            state.block_notified = False
        return state

    def check_allowed(self, ip: str) -> tuple[bool, str | None, float]:
        now = float(self._clock())
        with self._lock:
            state = self._states.get(ip)
            if state is None:
                return True, None, 0.0
            if now < state.blocked_until:
                return False, "blocked", max(0.0, state.blocked_until - now)
            if state.blocked_until > 0.0 and now >= state.blocked_until:
                state.blocked_until = 0.0
                state.block_notified = False
                state.auth_failures = 0
                state.probe_failures = 0
                state.cooldown_until = 0.0
                return True, None, 0.0
            if now < state.cooldown_until:
                return False, "backoff", max(0.0, state.cooldown_until - now)
            return True, None, 0.0

    def _apply_failure(self, ip: str, field: str, free_limit: int, hard_limit: int, reason: str) -> tuple[str, float]:
        now = float(self._clock())
        notify = False
        with self._lock:
            state = self._get_state_locked(ip, now)
            if now < state.blocked_until:
                return "blocked", max(0.0, state.blocked_until - now)
            state.last_failure = now
            count = getattr(state, field) + 1
            setattr(state, field, count)
            if count <= free_limit:
                action, wait = "allowed", 0.0
            elif count < hard_limit:
                exponent = count - free_limit - 1
                wait = min(self.backoff_max, self.backoff_base * (2 ** exponent))
                state.cooldown_until = max(state.cooldown_until, now + wait)
                action = "backoff"
            else:
                state.blocked_until = now + self.block_seconds
                state.cooldown_until = state.blocked_until
                action, wait = "blocked", self.block_seconds
                if not state.block_notified:
                    state.block_notified = True
                    notify = True
        if notify and callable(self.on_ip_blocked):
            try:
                self.on_ip_blocked(ip, reason)
            except Exception:
                pass
        return action, wait

    def record_auth_failure(self, ip: str) -> tuple[str, float]:
        return self._apply_failure(
            ip,
            "auth_failures",
            self.free_attempts,
            self.hard_block_attempts,
            "auth_failures",
        )

    def record_probe_failure(self, ip: str) -> tuple[str, float]:
        return self._apply_failure(
            ip,
            "probe_failures",
            self.free_probes,
            self.hard_block_probes,
            "invalid_probes",
        )

    def record_success(self, ip: str) -> None:
        now = float(self._clock())
        with self._lock:
            state = self._states.get(ip)
            if state is not None and now >= state.blocked_until:
                self._states.pop(ip, None)

    def is_blocked(self, ip: str) -> bool:
        now = float(self._clock())
        with self._lock:
            state = self._states.get(ip)
            return state is not None and now < state.blocked_until

    def blocked_ips(self) -> tuple[str, ...]:
        now = float(self._clock())
        with self._lock:
            return tuple(ip for ip, state in self._states.items() if now < state.blocked_until)
