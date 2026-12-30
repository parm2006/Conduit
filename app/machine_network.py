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
import select
import socket
import struct
import threading
import time

from app.wire_stealth import (
    CONDUIT_DISCOVERY_UDP_KEY,
    open_udp_packet,
    seal_udp_packet,
)

logger = logging.getLogger(__name__)
_DISCOVERY_UDP_AAD = b"conduit-discover-v1"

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


def _iter_arp_table_entries():
    """Yield ``(ip_str, mac_str, dw_type)`` from the Windows IPv4 ARP table."""
    if os.name != "nt":
        return
    dll = _iphlpapi()
    if dll is None:
        return
    buf = None
    for _attempt in range(3):
        size = wintypes.ULONG(0)
        rc = dll.GetIpNetTable(None, ctypes.byref(size), False)
        if size.value < 4 or rc not in (0, 122):  # 122 = ERROR_INSUFFICIENT_BUFFER
            return
        buf = (ctypes.c_ubyte * size.value)()
        rc = dll.GetIpNetTable(ctypes.byref(buf), ctypes.byref(size), False)
        if rc == 0:
            break
        if rc != 122:
            return
    else:
        return

    raw = bytes(buf)
    if len(raw) < 4:
        return
    count = struct.unpack_from("<I", raw, 0)[0]
    max_rows = (len(raw) - 4) // _MIB_IPNETROW_SIZE
    row_count = min(count, max_rows)
    offset = 4
    for _ in range(row_count):
        _idx, phys_len = struct.unpack_from("<II", raw, offset)
        mac_bytes = raw[offset + 8:offset + 8 + min(phys_len, 8)]
        dw_addr, dw_type = struct.unpack_from("<II", raw, offset + 16)
        offset += _MIB_IPNETROW_SIZE
        if phys_len != 6 or dw_type not in (_MIB_TYPE_DYNAMIC, _MIB_TYPE_STATIC):
            continue
        mac_str = normalize_mac(":".join(f"{b:02X}" for b in mac_bytes[:6]))
        if mac_str is None:
            continue
        ip_str = socket.inet_ntoa(struct.pack("<I", dw_addr))
        if not is_lan_ipv4(ip_str):
            continue
        yield ip_str, mac_str, dw_type


def cached_mac_for_ipv4(ip_str):
    """Return cached ARP-table MAC for a LAN IPv4 address without network I/O."""
    if os.name != "nt" or not is_lan_ipv4(ip_str):
        return None
    normalized_ip = ipaddress.IPv4Address(ip_str.strip()).compressed
    static_match = None
    for entry_ip, entry_mac, dw_type in _iter_arp_table_entries():
        if entry_ip != normalized_ip:
            continue
        if dw_type == _MIB_TYPE_DYNAMIC:
            return entry_mac
        if static_match is None:
            static_match = entry_mac
    return static_match


def _send_arp_mac_for_ipv4(ip_str):
    """Resolve an IPv4 address on the local LAN via Windows SendARP."""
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


def mac_for_ipv4(ip_str):
    """Resolve an IPv4 address on the local LAN via ARP cache then Windows SendARP."""
    if os.name != "nt" or not is_lan_ipv4(ip_str):
        return None
    normalized_ip = ipaddress.IPv4Address(ip_str.strip()).compressed
    cached = cached_mac_for_ipv4(normalized_ip)
    if cached is not None:
        return cached
    return _send_arp_mac_for_ipv4(normalized_ip)


class _IP_ADDR_STRING(ctypes.Structure):
    pass


_IP_ADDR_STRING._fields_ = [
    ("Next", ctypes.POINTER(_IP_ADDR_STRING)),
    ("IpAddress", ctypes.c_char * 16),
    ("IpMask", ctypes.c_char * 16),
    ("Context", wintypes.DWORD),
]


class _IP_ADAPTER_INFO(ctypes.Structure):
    pass


_IP_ADAPTER_INFO._fields_ = [
    ("Next", ctypes.POINTER(_IP_ADAPTER_INFO)),
    ("ComboIndex", wintypes.DWORD),
    ("AdapterName", ctypes.c_char * 260),
    ("Description", ctypes.c_char * 132),
    ("AddressLength", wintypes.UINT),
    ("Address", ctypes.c_ubyte * 8),
    ("Index", wintypes.DWORD),
    ("Type", wintypes.UINT),
    ("DhcpEnabled", wintypes.UINT),
    ("CurrentIpAddress", ctypes.POINTER(_IP_ADDR_STRING)),
    ("IpAddressList", _IP_ADDR_STRING),
]


def _local_ipv4_adapters():
    """Return active non-loopback Windows IPv4 adapters with MAC, IP, mask, and broadcast."""
    if os.name != "nt":
        return []
    dll = _iphlpapi()
    if dll is None:
        return []
    buf = None
    for _attempt in range(3):
        size = wintypes.ULONG(0)
        rc = dll.GetAdaptersInfo(None, ctypes.byref(size))
        if size.value <= 0 or rc not in (0, 111):  # 111 = ERROR_BUFFER_OVERFLOW
            return []
        buf = (ctypes.c_ubyte * size.value)()
        rc = dll.GetAdaptersInfo(ctypes.byref(buf), ctypes.byref(size))
        if rc == 0:
            break
        if rc != 111:
            return []
    else:
        return []

    adapters = []
    ptr = ctypes.cast(ctypes.byref(buf), ctypes.POINTER(_IP_ADAPTER_INFO))
    while ptr:
        adapter = ptr.contents
        addr_len = int(adapter.AddressLength)
        mac = None
        if addr_len == 6:
            mac = normalize_mac(":".join(f"{adapter.Address[i]:02X}" for i in range(6)))
        if mac is not None:
            cur = ctypes.pointer(adapter.IpAddressList)
            while cur:
                ip_raw = cur.contents.IpAddress.decode("ascii", "ignore").split("\x00", 1)[0].strip()
                mask_raw = cur.contents.IpMask.decode("ascii", "ignore").split("\x00", 1)[0].strip()
                if is_lan_ipv4(ip_raw) and mask_raw:
                    try:
                        ip_norm = ipaddress.IPv4Address(ip_raw).compressed
                        network = ipaddress.IPv4Network(f"{ip_norm}/{mask_raw}", strict=False)
                        adapters.append({
                            "mac": mac,
                            "ip": ip_norm,
                            "mask": str(network.netmask),
                            "broadcast": str(network.broadcast_address),
                            "network": network,
                        })
                    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError):
                        pass
                cur = cur.contents.Next
        ptr = adapter.Next
    return adapters


def local_macs():
    """Return deduplicated canonical MAC addresses for active local IPv4 adapters."""
    seen = []
    for adapter in _local_ipv4_adapters():
        mac = adapter.get("mac")
        if mac and mac not in seen:
            seen.append(mac)
    if not seen:
        fallback = local_mac_for_ip()
        if fallback:
            seen.append(fallback)
    return seen


def arp_ips_for_mac(mac_address):
    """Return cached LAN IPv4 addresses matching ``mac_address`` (dynamic first)."""
    target_mac = normalize_mac(mac_address)
    if target_mac is None or os.name != "nt":
        return []
    dynamic_ips = []
    static_ips = []
    seen = set()
    for ip_str, mac_str, dw_type in _iter_arp_table_entries():
        if mac_str != target_mac or ip_str in seen:
            continue
        seen.add(ip_str)
        if dw_type == _MIB_TYPE_DYNAMIC:
            dynamic_ips.append(ip_str)
        else:
            static_ips.append(ip_str)
    return dynamic_ips + static_ips


def local_mac_for_ip(ip_str=None):
    """Return MAC address for ``ip_str`` (if LAN IPv4) or default local LAN adapter."""
    adapters = _local_ipv4_adapters()
    if is_lan_ipv4(ip_str):
        normalized = ipaddress.IPv4Address(ip_str.strip()).compressed
        for adapter in adapters:
            if adapter.get("ip") == normalized and adapter.get("mac"):
                return adapter["mac"]
        mac = mac_for_ipv4(normalized)
        if mac is not None:
            return mac
    local_ip = _default_local_lan_ip()
    if local_ip is not None:
        for adapter in adapters:
            if adapter.get("ip") == local_ip and adapter.get("mac"):
                return adapter["mac"]
        mac = mac_for_ipv4(local_ip)
        if mac is not None:
            return mac
    for adapter in adapters:
        if adapter.get("mac"):
            return adapter["mac"]
    return None


def _discovery_digest(value, nonce):
    return hashlib.sha256(f"{value}:{nonce}".encode("utf-8")).hexdigest()


def _normalized_machine_id(value):
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


class LanDiscoveryResponder:
    """Privacy-preserving UDP responder matching SHA-256(mac_or_id : nonce) probes."""

    def __init__(
        self,
        port,
        *,
        server_port,
        get_mac=None,
        get_macs=None,
        get_machine_id=None,
        extra_packet_handler=None,
        allow_legacy_discovery=True,
        host="0.0.0.0",
    ):
        self.port = int(port)
        self.server_port = int(server_port)
        self.host = host
        self._get_mac = get_mac
        self._get_macs = get_macs
        self._get_machine_id = get_machine_id or (lambda: None)
        self._extra_packet_handler = extra_packet_handler
        self._allow_legacy_discovery = bool(allow_legacy_discovery)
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

    def send_datagram(self, payload, addr):
        with self._lock:
            sock = self._sock
            if sock is None or not self._enabled or self._paused:
                return False
        try:
            sock.sendto(payload, addr)
            return True
        except OSError:
            return False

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
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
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
            reply = self._build_reply(data) if self._allow_legacy_discovery else None
            if reply is None:
                handler = self._extra_packet_handler
                if handler is not None:
                    def _send_reply(payload, addr):
                        try:
                            sock.sendto(payload, addr)
                        except OSError:
                            pass

                    try:
                        handler(data, sender, _send_reply)
                    except Exception as error:
                        logger.debug("Extra UDP discovery handler failed (%s)", type(error).__name__)
                continue
            try:
                sock.sendto(reply, sender)
            except OSError:
                pass

    def _collect_macs(self):
        raw = None
        if self._get_macs is not None:
            raw = self._get_macs()
        elif self._get_mac is not None:
            raw = self._get_mac()
        else:
            raw = local_macs()
        if isinstance(raw, str):
            items = [raw]
        elif raw is None:
            items = []
        else:
            items = list(raw)
        macs = []
        for item in items:
            norm = normalize_mac(item)
            if norm is not None and norm not in macs:
                macs.append(norm)
        return macs

    def _build_reply(self, payload):
        plaintext = open_udp_packet(
            CONDUIT_DISCOVERY_UDP_KEY,
            payload,
            aad=_DISCOVERY_UDP_AAD,
        )
        if plaintext is None:
            return None
        try:
            msg = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if type(msg) is not dict or msg.get("type") != "conduit_discover":
            return None
        nonce = msg.get("nonce")
        if not isinstance(nonce, str) or not _NONCE_PATTERN.fullmatch(nonce):
            return None

        macs = self._collect_macs()
        machine_id = _normalized_machine_id(self._get_machine_id())
        expected_mac_hashes = [_discovery_digest(mac, nonce) for mac in macs]
        expected_id_hash = _discovery_digest(machine_id, nonce) if machine_id else None

        req_mac_hash = msg.get("mac_hash")
        req_id_hash = msg.get("machine_id_hash")

        matched_mac_hash = None
        if isinstance(req_mac_hash, str):
            folded_req_mac = req_mac_hash.casefold()
            for expected_hash in expected_mac_hashes:
                if hmac.compare_digest(folded_req_mac, expected_hash):
                    matched_mac_hash = expected_hash
                    break

        mac_matched = matched_mac_hash is not None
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
        if matched_mac_hash is not None:
            response["mac_hash"] = matched_mac_hash
        elif expected_mac_hashes:
            response["mac_hash"] = expected_mac_hashes[0]
        if expected_id_hash is not None:
            response["machine_id_hash"] = expected_id_hash
        raw_reply = json.dumps(response, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        sealed = seal_udp_packet(
            CONDUIT_DISCOVERY_UDP_KEY,
            raw_reply,
            aad=_DISCOVERY_UDP_AAD,
        )
        if len(sealed) > _MAX_DISCOVERY_PACKET_BYTES:
            return None
        return sealed


def discover_server_ip(
    mac_address,
    server_port,
    *,
    machine_id=None,
    discovery_port=None,
    timeout=1.5,
    target_host="255.255.255.255",
    allow_loopback=False,
):
    """Broadcast hashed MAC/machine-id UDP probes across active LAN interfaces and return Server IPv4."""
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
    raw_probe = json.dumps(probe, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    encoded = seal_udp_packet(
        CONDUIT_DISCOVERY_UDP_KEY,
        raw_probe,
        aad=_DISCOVERY_UDP_AAD,
    )

    socket_targets = []
    try:
        if target_host == "255.255.255.255":
            seen_ifaces = set()
            for adapter in _local_ipv4_adapters():
                iface_ip = adapter.get("ip")
                bcast_ip = adapter.get("broadcast")
                if not iface_ip or iface_ip in seen_ifaces:
                    continue
                seen_ifaces.add(iface_ip)
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.setblocking(False)
                    sock.bind((iface_ip, 0))
                except OSError:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    continue
                destinations = [("255.255.255.255", target_port)]
                if bcast_ip and bcast_ip != "255.255.255.255":
                    destinations.insert(0, (bcast_ip, target_port))
                socket_targets.append((sock, destinations))

        if not socket_targets:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setblocking(False)
                bind_ip = (_default_local_lan_ip() or "0.0.0.0") if target_host == "255.255.255.255" else "0.0.0.0"
                try:
                    sock.bind((bind_ip, 0))
                except OSError:
                    sock.bind(("0.0.0.0", 0))
                socket_targets.append((sock, [(target_host, target_port)]))
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                return None

        timeout_sec = max(0.05, float(timeout))
        start = time.monotonic()
        deadline = start + timeout_sec
        scale = timeout_sec / 1.5
        probe_times = [start + offset * scale for offset in (0.0, 0.25, 0.60, 1.00)]
        next_probe_idx = 0

        def _send_probes():
            for sock, destinations in socket_targets:
                for dest in destinations:
                    try:
                        sock.sendto(encoded, dest)
                    except OSError:
                        pass

        sockets = [sock for sock, _dests in socket_targets]
        while True:
            now = time.monotonic()
            if now >= deadline:
                return None
            while next_probe_idx < len(probe_times) and now >= probe_times[next_probe_idx]:
                _send_probes()
                next_probe_idx += 1

            next_wait = deadline - now
            if next_probe_idx < len(probe_times):
                next_wait = min(next_wait, max(0.01, probe_times[next_probe_idx] - now))
            wait = min(next_wait, 0.1)

            try:
                readable, _, _ = select.select(sockets, [], [], wait)
            except (OSError, ValueError):
                return None
            for ready_sock in readable:
                while True:
                    try:
                        data, sender = ready_sock.recvfrom(_MAX_DISCOVERY_PACKET_BYTES + 1)
                    except (BlockingIOError, socket.timeout):
                        break
                    except OSError:
                        break
                    if not data or len(data) > _MAX_DISCOVERY_PACKET_BYTES:
                        continue
                    sender_ip = sender[0]
                    if not is_lan_ipv4(sender_ip):
                        if not (allow_loopback and sender_ip == "127.0.0.1"):
                            continue
                    plaintext = open_udp_packet(
                        CONDUIT_DISCOVERY_UDP_KEY,
                        data,
                        aad=_DISCOVERY_UDP_AAD,
                    )
                    if plaintext is None:
                        continue
                    try:
                        reply = json.loads(plaintext.decode("utf-8"))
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
        for sock, _dests in socket_targets:
            try:
                sock.close()
            except OSError:
                pass


def resolve_saved_machine_ip(
    record,
    *,
    arp_lookup=arp_ips_for_mac,
    mac_lookup=_send_arp_mac_for_ipv4,
    discover=discover_server_ip,
    local_adapters=_local_ipv4_adapters,
):
    """Resolve a saved server record strictly by MAC / machine identity (never saved IPs)."""
    if not isinstance(record, dict):
        return None, "unresolved"
    mac = normalize_mac(record.get("mac"))
    port = record.get("port")
    machine_id = _normalized_machine_id(record.get("machine_id"))

    if mac is not None:
        candidates = [c for c in arp_lookup(mac) if is_lan_ipv4(c)]
        local_networks = []
        if callable(local_adapters):
            try:
                local_networks = [
                    adapter["network"]
                    for adapter in local_adapters()
                    if adapter.get("network") is not None
                ]
            except Exception:
                local_networks = []
        if local_networks:
            def _subnet_rank(ip_str):
                try:
                    addr = ipaddress.IPv4Address(ip_str)
                    return 0 if any(addr in net for net in local_networks) else 1
                except ipaddress.AddressValueError:
                    return 1

            candidates.sort(key=_subnet_rank)
        for candidate in candidates:
            if mac_lookup(candidate) == mac:
                return candidate, "arp"

    if (mac is not None or machine_id is not None) and type(port) is int and 1 <= port <= 65533:
        discovered = discover(mac, port, machine_id=machine_id)
        if isinstance(discovered, str) and discovered.strip():
            return discovered.strip(), "lan_discovery"

    return None, "unresolved"
