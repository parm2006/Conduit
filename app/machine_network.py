"""MAC address lookup, ARP resolution, and privacy-preserving LAN discovery."""

import ctypes
from ctypes import wintypes
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import struct
import threading
import time

logger = logging.getLogger(__name__)

_MAC_PATTERN = re.compile(
    r"^(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$"
    r"|^[0-9a-fA-F]{12}$"
    r"|^(?:[0-9a-fA-F]{4}\.){2}[0-9a-fA-F]{4}$"
)
_NONCE_PATTERN = re.compile(r"^[0-9a-fA-F]{16,64}$")
_MIB_IPNETROW_SIZE = 24
_MIB_TYPE_DYNAMIC = 3
_MIB_TYPE_STATIC = 4
_MAX_DISCOVERY_PACKET_BYTES = 512


def normalize_mac(value):
    """Return canonical ``AA:BB:CC:DD:EE:FF`` unicast MAC, or ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not _MAC_PATTERN.fullmatch(stripped):
        return None
    hex_str = re.sub(r"[^0-9a-fA-F]", "", stripped).upper()
    if len(hex_str) != 12:
        return None
    if hex_str in {"000000000000", "FFFFFFFFFFFF"}:
        return None
    # Bit 0 of first octet indicates a multicast / group MAC, never a station NIC.
    if int(hex_str[:2], 16) & 1:
        return None
    return ":".join(hex_str[idx:idx + 2] for idx in range(0, 12, 2))


def is_lan_ipv4(ip_str):
    """Return True when ``ip_str`` is a unicast non-loopback IPv4 address."""
    if not isinstance(ip_str, str):
        return False
    stripped = ip_str.strip()
    if not stripped:
        return False
    try:
        addr = ipaddress.IPv4Address(stripped)
    except ipaddress.AddressValueError:
        return False
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast:
        return False
    if int(addr) == 0xFFFFFFFF:
        return False
    return True


def _iphlpapi():
    if os.name != "nt":
        return None
    try:
        return ctypes.WinDLL("iphlpapi.dll", winmode=0x800)
    except OSError:
        return None


def _default_local_lan_ip():
    sock = None
    for target in (("10.255.255.255", 1), ("8.8.8.8", 80)):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(target)
            ip_str = sock.getsockname()[0]
            if is_lan_ipv4(ip_str):
                return ipaddress.IPv4Address(ip_str).compressed
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None
    return None


def mac_for_ipv4(ip_str):
    """Resolve an IPv4 address on the local LAN to its MAC via Windows SendARP."""
    if os.name != "nt" or not is_lan_ipv4(ip_str):
        return None
    normalized_ip = ipaddress.IPv4Address(ip_str.strip()).compressed
    dll = _iphlpapi()
    if dll is None:
        return None
    try:
        dest = struct.unpack("<I", socket.inet_aton(normalized_ip))[0]
        mac_buf = (ctypes.c_ubyte * 8)()
        length = wintypes.ULONG(6)
        rc = dll.SendARP(
            wintypes.ULONG(dest),
            wintypes.ULONG(0),
            ctypes.byref(mac_buf),
            ctypes.byref(length),
        )
    except Exception:
        return None
    if rc != 0 or length.value != 6:
        return None
    formatted = ":".join(f"{mac_buf[i]:02X}" for i in range(6))
    return normalize_mac(formatted)


def arp_ips_for_mac(mac_address):
    """Return cached LAN IPv4 addresses matching ``mac_address`` (dynamic first)."""
    target_mac = normalize_mac(mac_address)
    if target_mac is None or os.name != "nt":
        return []
    dll = _iphlpapi()
    if dll is None:
        return []
    buf = None
    for _attempt in range(3):
        size = wintypes.ULONG(0)
        rc = dll.GetIpNetTable(None, ctypes.byref(size), False)
        if size.value < 4 or rc not in (0, 122):  # 122 = ERROR_INSUFFICIENT_BUFFER
            return []
        buf = (ctypes.c_ubyte * size.value)()
        rc = dll.GetIpNetTable(ctypes.byref(buf), ctypes.byref(size), False)
        if rc == 0:
            break
        if rc != 122:
            return []
    else:
        return []

    raw = bytes(buf)
    if len(raw) < 4:
        return []
    count = struct.unpack_from("<I", raw, 0)[0]
    max_rows = (len(raw) - 4) // _MIB_IPNETROW_SIZE
    row_count = min(count, max_rows)

    dynamic_ips = []
    static_ips = []
    seen = set()
    offset = 4
    for _ in range(row_count):
        _idx, phys_len = struct.unpack_from("<II", raw, offset)
        mac_bytes = raw[offset + 8:offset + 8 + min(phys_len, 8)]
        dw_addr, dw_type = struct.unpack_from("<II", raw, offset + 16)
        offset += _MIB_IPNETROW_SIZE
        if phys_len != 6 or dw_type not in (_MIB_TYPE_DYNAMIC, _MIB_TYPE_STATIC):
            continue
        formatted = ":".join(f"{b:02X}" for b in mac_bytes[:6])
        if normalize_mac(formatted) != target_mac:
            continue
        ip_str = socket.inet_ntoa(struct.pack("<I", dw_addr))
        if not is_lan_ipv4(ip_str) or ip_str in seen:
            continue
        seen.add(ip_str)
        if dw_type == _MIB_TYPE_DYNAMIC:
            dynamic_ips.append(ip_str)
        else:
            static_ips.append(ip_str)
    return dynamic_ips + static_ips


def local_mac_for_ip(ip_str=None):
    """Return MAC address for ``ip_str`` (if LAN IPv4) or default local LAN adapter."""
    if is_lan_ipv4(ip_str):
        mac = mac_for_ipv4(ip_str)
        if mac is not None:
            return mac
    local_ip = _default_local_lan_ip()
    if local_ip is None:
        return None
    return mac_for_ipv4(local_ip)


def _discovery_digest(value, nonce):
    return hashlib.sha256(f"{value}:{nonce}".encode("utf-8")).hexdigest()


def _normalized_machine_id(value):
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


class LanDiscoveryResponder:
    """Privacy-preserving UDP responder matching SHA-256(mac_or_id : nonce) probes."""

    def __init__(self, port, *, server_port, get_mac=None, get_machine_id=None, host="0.0.0.0"):
        self.port = int(port)
        self.server_port = int(server_port)
        self.host = host
        self._get_mac = get_mac or local_mac_for_ip
        self._get_machine_id = get_machine_id or (lambda: None)
        self._lock = threading.RLock()
        self._enabled = False
        self._paused = False
        self._sock = None
        self._thread = None

    def start(self):
        with self._lock:
            self._enabled = True
            self._paused = False
            return self._bind_locked()

    def stop(self):
        with self._lock:
            self._enabled = False
            self._paused = False
            sock, thread = self._detach_locked()
        self._close_and_join(sock, thread)

    def pause(self):
        """Release UDP port (e.g. before native H.264 streamer binds stream_port)."""
        with self._lock:
            self._paused = True
            sock, thread = self._detach_locked()
        self._close_and_join(sock, thread)

    def resume(self):
        with self._lock:
            if not self._enabled:
                return False
            self._paused = False
            return self._bind_locked()

    def _detach_locked(self):
        sock = self._sock
        thread = self._thread
        self._sock = None
        self._thread = None
        return sock, thread

    @staticmethod
    def _close_and_join(sock, thread):
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _bind_locked(self):
        if self._sock is not None:
            return True
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((self.host, self.port))
            sock.settimeout(0.5)
        except OSError as error:
            logger.debug("LAN discovery listener could not bind UDP %s:%d (%s)", self.host, self.port, error)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            return False
        self._sock = sock
        thread = threading.Thread(
            target=self._serve,
            args=(sock,),
            name=f"conduit-lan-discovery-{self.port}",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return True

    def _serve(self, sock):
        while True:
            with self._lock:
                if self._sock is not sock or not self._enabled or self._paused:
                    return
            try:
                data, sender = sock.recvfrom(_MAX_DISCOVERY_PACKET_BYTES + 1)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data or len(data) > _MAX_DISCOVERY_PACKET_BYTES:
                continue
            reply = self._build_reply(data)
            if reply is None:
                continue
            try:
                sock.sendto(reply, sender)
            except OSError:
                pass

    def _build_reply(self, payload):
        try:
            msg = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if type(msg) is not dict or msg.get("type") != "conduit_discover":
            return None
        nonce = msg.get("nonce")
        if not isinstance(nonce, str) or not _NONCE_PATTERN.fullmatch(nonce):
            return None

        mac = normalize_mac(self._get_mac())
        machine_id = _normalized_machine_id(self._get_machine_id())
        expected_mac_hash = _discovery_digest(mac, nonce) if mac else None
        expected_id_hash = _discovery_digest(machine_id, nonce) if machine_id else None

        req_mac_hash = msg.get("mac_hash")
        req_id_hash = msg.get("machine_id_hash")

        mac_matched = (
            expected_mac_hash is not None
            and isinstance(req_mac_hash, str)
            and hmac.compare_digest(req_mac_hash.casefold(), expected_mac_hash)
        )
        id_matched = (
            expected_id_hash is not None
            and isinstance(req_id_hash, str)
            and hmac.compare_digest(req_id_hash.casefold(), expected_id_hash)
        )
        if not (mac_matched or id_matched):
            return None

        response = {
            "type": "conduit_discover_reply",
            "nonce": nonce,
            "port": self.server_port,
        }
        if expected_mac_hash is not None:
            response["mac_hash"] = expected_mac_hash
        if expected_id_hash is not None:
            response["machine_id_hash"] = expected_id_hash
        return json.dumps(response, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def discover_server_ip(
    mac_address,
    server_port,
    *,
    machine_id=None,
    discovery_port=None,
    timeout=0.6,
    target_host="255.255.255.255",
    allow_loopback=False,
):
    """Broadcast hashed MAC/machine-id UDP probe and return responding Server IPv4."""
    mac = normalize_mac(mac_address)
    norm_id = _normalized_machine_id(machine_id)
    if mac is None and norm_id is None:
        return None
    if isinstance(server_port, bool) or not isinstance(server_port, int) or not (1 <= server_port <= 65533):
        return None
    target_port = int(discovery_port) if discovery_port is not None else server_port + 3
    if not (1 <= target_port <= 65535):
        return None

    nonce = secrets.token_hex(16)
    expected_mac_hash = _discovery_digest(mac, nonce) if mac else None
    expected_id_hash = _discovery_digest(norm_id, nonce) if norm_id else None

    probe = {"type": "conduit_discover", "nonce": nonce}
    if expected_mac_hash is not None:
        probe["mac_hash"] = expected_mac_hash
    if expected_id_hash is not None:
        probe["machine_id_hash"] = expected_id_hash
    encoded = json.dumps(probe, separators=(",", ":"), ensure_ascii=True).encode("utf-8")

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        bind_ip = (_default_local_lan_ip() or "0.0.0.0") if target_host == "255.255.255.255" else "0.0.0.0"
        try:
            sock.bind((bind_ip, 0))
        except OSError:
            sock.bind(("0.0.0.0", 0))
        deadline = time.monotonic() + float(timeout)
        second_probe_at = time.monotonic() + min(0.2, float(timeout) * 0.4)
        sent_second = False
        sock.sendto(encoded, (target_host, target_port))

        while True:
            now = time.monotonic()
            if now >= deadline:
                return None
            if not sent_second and now >= second_probe_at:
                sent_second = True
                try:
                    sock.sendto(encoded, (target_host, target_port))
                except OSError:
                    pass
            wait = min(deadline - now, 0.1 if sent_second else max(0.01, second_probe_at - now))
            sock.settimeout(wait)
            try:
                data, sender = sock.recvfrom(_MAX_DISCOVERY_PACKET_BYTES + 1)
            except socket.timeout:
                continue
            if not data or len(data) > _MAX_DISCOVERY_PACKET_BYTES:
                continue
            sender_ip = sender[0]
            if not is_lan_ipv4(sender_ip):
                if not (allow_loopback and sender_ip == "127.0.0.1"):
                    continue
            try:
                reply = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if type(reply) is not dict or reply.get("type") != "conduit_discover_reply":
                continue
            if not hmac.compare_digest(str(reply.get("nonce", "")), nonce):
                continue
            if reply.get("port") != server_port:
                continue
            reply_mac_hash = reply.get("mac_hash")
            reply_id_hash = reply.get("machine_id_hash")
            mac_ok = (
                expected_mac_hash is not None
                and isinstance(reply_mac_hash, str)
                and hmac.compare_digest(reply_mac_hash.casefold(), expected_mac_hash)
            )
            id_ok = (
                expected_id_hash is not None
                and isinstance(reply_id_hash, str)
                and hmac.compare_digest(reply_id_hash.casefold(), expected_id_hash)
            )
            if mac_ok or id_ok:
                return sender_ip
    except OSError:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def resolve_saved_machine_ip(
    record,
    *,
    arp_lookup=arp_ips_for_mac,
    mac_lookup=mac_for_ipv4,
    discover=discover_server_ip,
):
    """Resolve a saved server record to ``(ip, method)`` using MAC first, then discovery."""
    if not isinstance(record, dict):
        return None, "unresolved"
    mac = normalize_mac(record.get("mac"))
    last_ip = record.get("ip")
    if isinstance(last_ip, str):
        last_ip = last_ip.strip() or None
    else:
        last_ip = None
    port = record.get("port")
    machine_id = _normalized_machine_id(record.get("machine_id"))

    if mac is not None:
        for candidate in arp_lookup(mac):
            if mac_lookup(candidate) == mac:
                return candidate, "arp"
        if is_lan_ipv4(last_ip) and mac_lookup(last_ip) == mac:
            return last_ip, "arp_last_ip"

    if (mac is not None or machine_id is not None) and type(port) is int and 1 <= port <= 65533:
        discovered = discover(mac, port, machine_id=machine_id)
        if isinstance(discovered, str) and discovered.strip():
            return discovered.strip(), "lan_discovery"

    if last_ip is not None:
        return last_ip, "last_ip_fallback"
    return None, "unresolved"
