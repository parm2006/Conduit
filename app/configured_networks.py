"""Configured Networks: DPAPI-protected identity groups and crypto protocol helpers.

Replaces SSID-based Wi-Fi startup with cryptographically verified machine groups
that automatically recognize and connect to each other across any local network.
"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass, replace
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from app.display_topology import (
    ActiveTopology,
    Display,
    DraftTopology,
    MachineDisplayGroup,
    NativeRect,
    PlacedMachine,
    ValidatedTopology,
)
from app.dpapi import WindowsDataProtector
from app.machine_network import _local_ipv4_adapters, is_lan_ipv4, normalize_mac
from app.safe_errors import error_name
from app.wire_stealth import open_udp_packet, seal_udp_packet

logger = logging.getLogger(__name__)
_CN_UDP_AAD = b"conduit-cn-v1"

DEFAULT_CONFIGURED_NETWORKS_ROOT = (
    Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Conduit" / "configured_networks"
)
SCHEMA_VERSION = 1
MAX_CONFIGURED_NETWORKS = 8
MAX_MEMBERS_PER_NETWORK = 3
MAX_PACKET_BYTES = 512
TRIGGER_MAX_AGE_SECONDS = 30.0
COOLDOWN_AFTER_MANUAL_STOP_SECONDS = 15.0
MANUAL_DISCONNECT_BOOT_TOLERANCE_SECONDS = 60.0
MAX_STORE_FILE_BYTES = 256 * 1024
MAX_MANUAL_DISCONNECT_FILE_BYTES = 16 * 1024

_HEX_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_NONCE_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_VALID_ROLES = frozenset(("server", "client"))


def _clean_text(value, field_name, *, max_length=128, allow_empty=False):
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = re.sub(r"[\r\n\0]+", " ", value).strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} cannot be empty")
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].strip()
    if not allow_empty and not all(ch.isprintable() for ch in cleaned):
        raise ValueError(f"{field_name} must be printable")
    return cleaned


def _validate_hex(value, pattern, field_name):
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a hex string")
    stripped = value.strip()
    if not pattern.fullmatch(stripped):
        raise ValueError(f"{field_name} has an invalid hex format")
    return stripped.lower()


def _validate_port(value):
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 65532):
        raise ValueError("port must be an integer between 1 and 65532")
    return value


def _validate_timestamp(value, default=None):
    if value is None:
        return time.time() if default is None else float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timestamp must be a number")
    return float(value)


def _atomic_write(path: Path, data: bytes):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _canonical_json(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def system_boot_epoch() -> float:
    """Return approximate Unix epoch of the current OS boot (0.0 if unavailable)."""
    if os.name != "nt":
        return 0.0
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_tick = kernel32.GetTickCount64
        get_tick.argtypes = []
        get_tick.restype = ctypes.c_ulonglong
        uptime_seconds = get_tick() / 1000.0
        return max(0.0, time.time() - uptime_seconds)
    except (AttributeError, OSError):
        return 0.0


def local_network_signature() -> str:
    """Return a privacy-safe hash representing the active local IPv4 adapter set."""
    entries = sorted(
        (
            str(adapter.get("ip") or ""),
            str(adapter.get("broadcast") or ""),
            str(adapter.get("mac") or ""),
        )
        for adapter in _local_ipv4_adapters()
        if adapter.get("ip")
    )
    if not entries:
        return "offline"
    return hashlib.sha256(_canonical_json(entries)).hexdigest()[:32]


def _encode_packet(payload: dict) -> bytes:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(raw) > MAX_PACKET_BYTES:
        raise ValueError(f"configured network packet exceeds {MAX_PACKET_BYTES} bytes")
    return raw


def _decode_packet(data: bytes) -> dict | None:
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_PACKET_BYTES:
        return None
    try:
        msg = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return msg if type(msg) is dict else None


def _seal_cn_packet(network: ConfiguredNetwork, payload: dict) -> bytes:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    sealed = seal_udp_packet(bytes.fromhex(network.network_key), raw, aad=_CN_UDP_AAD)
    if len(sealed) > MAX_PACKET_BYTES:
        raise ValueError(f"configured network packet exceeds {MAX_PACKET_BYTES} bytes")
    return sealed


def _open_cn_packet(network: ConfiguredNetwork, data: bytes) -> dict | None:
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_PACKET_BYTES:
        return None
    plaintext = open_udp_packet(bytes.fromhex(network.network_key), data, aad=_CN_UDP_AAD)
    if plaintext is None:
        return None
    try:
        msg = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return msg if type(msg) is dict else None


def public_key_hex_from_private_key(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return raw.hex()


def generate_signing_keypair() -> tuple[Ed25519PrivateKey, str]:
    private_key = Ed25519PrivateKey.generate()
    return private_key, public_key_hex_from_private_key(private_key)


def generate_network_id() -> str:
    return secrets.token_hex(16)


def generate_network_key() -> str:
    return secrets.token_hex(32)


def sign_bytes(private_key: Ed25519PrivateKey, message: bytes) -> str:
    signature = private_key.sign(bytes(message))
    return base64.b64encode(signature).decode("ascii")


def verify_signature(public_key_hex: str, signature_b64: str, message: bytes) -> bool:
    try:
        if not isinstance(public_key_hex, str) or not _HEX_64_RE.fullmatch(public_key_hex.strip()):
            return False
        if not isinstance(signature_b64, str) or not signature_b64.strip():
            return False
        raw_key = bytes.fromhex(public_key_hex.strip())
        if len(raw_key) != 32:
            return False
        signature = base64.b64decode(signature_b64.strip().encode("ascii"), validate=True)
        if len(signature) != 64:
            return False
        pub = Ed25519PublicKey.from_public_bytes(raw_key)
        pub.verify(signature, bytes(message))
        return True
    except (InvalidSignature, ValueError, TypeError, UnicodeError):
        return False


def derive_net_tag(network_key_hex: str, nonce_hex: str) -> str:
    key = bytes.fromhex(_validate_hex(network_key_hex, _HEX_64_RE, "network_key"))
    nonce = _validate_hex(nonce_hex, _NONCE_RE, "nonce")
    digest = hmac.new(key, f"conduit-cn-net-v1|{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:32]


def derive_member_tag(network_key_hex: str, nonce_hex: str, machine_id: str) -> str:
    key = bytes.fromhex(_validate_hex(network_key_hex, _HEX_64_RE, "network_key"))
    nonce = _validate_hex(nonce_hex, _NONCE_RE, "nonce")
    mid = _clean_text(machine_id, "machine_id", max_length=256)
    digest = hmac.new(
        key,
        f"conduit-cn-mem-v1|{nonce}|{mid}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:32]


# ---------------------------------------------------------------------------
# Enrollment & TLS-bound control authentication signatures
# ---------------------------------------------------------------------------

def _enroll_pop_message(enroll_id: str, client_machine_id: str, client_public_key: str, client_cert_fp: str) -> bytes:
    return _canonical_json({
        "domain": "conduit-cn-enroll-pop-v1",
        "enroll_id": _clean_text(enroll_id, "enroll_id", max_length=128),
        "machine_id": _clean_text(client_machine_id, "machine_id", max_length=256),
        "public_key": _validate_hex(client_public_key, _HEX_64_RE, "public_key"),
        "cert_fingerprint": _validate_hex(client_cert_fp, _HEX_64_RE, "cert_fingerprint"),
    })


def sign_enroll_pop(
    private_key: Ed25519PrivateKey,
    *,
    enroll_id: str,
    client_machine_id: str,
    client_public_key: str,
    client_cert_fp: str,
) -> str:
    return sign_bytes(
        private_key,
        _enroll_pop_message(enroll_id, client_machine_id, client_public_key, client_cert_fp),
    )


def verify_enroll_pop(
    *,
    enroll_id: str,
    client_machine_id: str,
    client_public_key: str,
    client_cert_fp: str,
    signature_b64: str,
) -> bool:
    try:
        msg = _enroll_pop_message(enroll_id, client_machine_id, client_public_key, client_cert_fp)
    except ValueError:
        return False
    return verify_signature(client_public_key, signature_b64, msg)


def _enroll_bundle_message(enroll_id: str, network_dict: dict) -> bytes:
    return _canonical_json({
        "domain": "conduit-cn-enroll-bundle-v1",
        "enroll_id": _clean_text(enroll_id, "enroll_id", max_length=128),
        "network": network_dict,
    })


def sign_enroll_bundle(private_key: Ed25519PrivateKey, *, enroll_id: str, network: ConfiguredNetwork) -> str:
    return sign_bytes(private_key, _enroll_bundle_message(enroll_id, network.to_dict()))


def verify_enroll_bundle(
    server_public_key: str,
    *,
    enroll_id: str,
    network_dict: dict,
    signature_b64: str,
) -> bool:
    try:
        network = ConfiguredNetwork.from_dict(network_dict)
        msg = _enroll_bundle_message(enroll_id, network.to_dict())
    except ValueError:
        return False
    return verify_signature(server_public_key, signature_b64, msg)


def _topology_sync_message(network_id: str, topology_dict: dict | None, updated_at: float) -> bytes:
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
        raise ValueError("updated_at must be a number")
    return _canonical_json({
        "domain": "conduit-cn-topology-sync-v1",
        "network_id": _validate_hex(network_id, _HEX_32_RE, "network_id"),
        "topology": topology_dict,
        "updated_at": round(float(updated_at), 3),
    })


def sign_topology_sync(
    private_key: Ed25519PrivateKey,
    *,
    network_id: str,
    topology_dict: dict | None,
    updated_at: float,
) -> str:
    return sign_bytes(private_key, _topology_sync_message(network_id, topology_dict, updated_at))


def verify_topology_sync(
    server_public_key: str,
    *,
    network_id: str,
    topology_dict: dict | None,
    updated_at: float,
    signature_b64: str,
) -> bool:
    try:
        if topology_dict is not None:
            if not isinstance(topology_dict, dict):
                return False
            if deserialize_topology_for_network(topology_dict) is None:
                return False
        msg = _topology_sync_message(network_id, topology_dict, updated_at)
    except ValueError:
        return False
    return verify_signature(server_public_key, signature_b64, msg)


def _auth_transcript(
    role_domain: str,
    *,
    network_id: str,
    server_cert_fp: str,
    server_machine_id: str,
    client_machine_id: str,
    client_nonce: str,
    server_nonce: str,
) -> bytes:
    return _canonical_json({
        "domain": role_domain,
        "network_id": _validate_hex(network_id, _HEX_32_RE, "network_id"),
        "server_cert_fp": _validate_hex(server_cert_fp, _HEX_64_RE, "server_cert_fp"),
        "server_machine_id": _clean_text(server_machine_id, "server_machine_id", max_length=256),
        "client_machine_id": _clean_text(client_machine_id, "client_machine_id", max_length=256),
        "client_nonce": _validate_hex(client_nonce, _NONCE_RE, "client_nonce"),
        "server_nonce": _validate_hex(server_nonce, _NONCE_RE, "server_nonce"),
    })


def sign_auth_server(
    private_key: Ed25519PrivateKey,
    *,
    network_id: str,
    server_cert_fp: str,
    server_machine_id: str,
    client_machine_id: str,
    client_nonce: str,
    server_nonce: str,
) -> str:
    msg = _auth_transcript(
        "conduit-cn-auth-server-v1",
        network_id=network_id,
        server_cert_fp=server_cert_fp,
        server_machine_id=server_machine_id,
        client_machine_id=client_machine_id,
        client_nonce=client_nonce,
        server_nonce=server_nonce,
    )
    return sign_bytes(private_key, msg)


def verify_auth_server(
    server_public_key: str,
    signature_b64: str,
    *,
    network_id: str,
    server_cert_fp: str,
    server_machine_id: str,
    client_machine_id: str,
    client_nonce: str,
    server_nonce: str,
) -> bool:
    try:
        msg = _auth_transcript(
            "conduit-cn-auth-server-v1",
            network_id=network_id,
            server_cert_fp=server_cert_fp,
            server_machine_id=server_machine_id,
            client_machine_id=client_machine_id,
            client_nonce=client_nonce,
            server_nonce=server_nonce,
        )
    except ValueError:
        return False
    return verify_signature(server_public_key, signature_b64, msg)


def sign_auth_client(
    private_key: Ed25519PrivateKey,
    *,
    network_id: str,
    server_cert_fp: str,
    server_machine_id: str,
    client_machine_id: str,
    client_nonce: str,
    server_nonce: str,
) -> str:
    msg = _auth_transcript(
        "conduit-cn-auth-client-v1",
        network_id=network_id,
        server_cert_fp=server_cert_fp,
        server_machine_id=server_machine_id,
        client_machine_id=client_machine_id,
        client_nonce=client_nonce,
        server_nonce=server_nonce,
    )
    return sign_bytes(private_key, msg)


def verify_auth_client(
    client_public_key: str,
    signature_b64: str,
    *,
    network_id: str,
    server_cert_fp: str,
    server_machine_id: str,
    client_machine_id: str,
    client_nonce: str,
    server_nonce: str,
) -> bool:
    try:
        msg = _auth_transcript(
            "conduit-cn-auth-client-v1",
            network_id=network_id,
            server_cert_fp=server_cert_fp,
            server_machine_id=server_machine_id,
            client_machine_id=client_machine_id,
            client_nonce=client_nonce,
            server_nonce=server_nonce,
        )
    except ValueError:
        return False
    return verify_signature(client_public_key, signature_b64, msg)


# ---------------------------------------------------------------------------
# Topology serialization helpers (mirrors app/preferences.py schema)
# ---------------------------------------------------------------------------

def _rect_values(rect: NativeRect) -> list[int]:
    return [rect.left, rect.top, rect.right, rect.bottom]


def serialize_topology_for_network(topology) -> dict | None:
    if topology is None:
        return None
    if not isinstance(topology, (ActiveTopology, ValidatedTopology, DraftTopology)):
        if isinstance(topology, dict):
            return topology if deserialize_topology_for_network(topology) is not None else None
        raise TypeError("topology must be a topology object or dict")
    machines = []
    for placed in topology.machines:
        displays = [
            {
                "display_id": display.display_id,
                "rect": _rect_values(display.rect),
                "work_rect": (
                    _rect_values(display.work_rect)
                    if display.work_rect is not None
                    else None
                ),
                "dpi_percent": display.dpi_percent,
                "orientation": display.orientation,
                "primary": display.primary,
                "enabled": display.enabled,
            }
            for display in placed.group.displays
        ]
        machines.append({
            "machine_id": placed.group.machine_id,
            "windows_name": placed.group.windows_name,
            "x": placed.x,
            "y": placed.y,
            "displays": displays,
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "server_id": topology.server_id,
        "machines": machines,
    }


def deserialize_topology_for_network(raw, *, activation_version: int = 1) -> ActiveTopology | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    try:
        if raw.get("schema_version") != SCHEMA_VERSION:
            return None
        machines = []
        for machine in raw["machines"]:
            displays = tuple(
                Display(
                    display_id=display["display_id"],
                    rect=NativeRect(*display["rect"]),
                    work_rect=(
                        NativeRect(*display["work_rect"])
                        if display.get("work_rect") is not None
                        else None
                    ),
                    dpi_percent=display["dpi_percent"],
                    orientation=display["orientation"],
                    primary=display["primary"],
                    enabled=display["enabled"],
                )
                for display in machine["displays"]
            )
            group = MachineDisplayGroup(
                machine_id=machine["machine_id"],
                windows_name=machine["windows_name"],
                displays=displays,
            )
            machines.append(PlacedMachine(group, x=machine["x"], y=machine["y"]))
        result = DraftTopology(
            server_id=raw["server_id"],
            machines=tuple(machines),
        ).validate()
        if not result.is_valid:
            return None
        return result.validated.activate(int(activation_version))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Configured network data models
# ---------------------------------------------------------------------------

def default_network_name(server_name: str, client_names) -> str:
    clean_server = _clean_text(server_name or "Server", "server_name", max_length=32)
    clean_clients = [
        _clean_text(name, "client_name", max_length=24)
        for name in client_names
        if isinstance(name, str) and name.strip()
    ]
    if not clean_clients:
        return clean_server[:80]
    return f"{clean_server} + {', '.join(clean_clients)}"[:80]


@dataclass(frozen=True)
class ConfiguredMember:
    machine_id: str
    windows_name: str
    role: str
    public_key: str
    cert_fingerprint: str
    mac: str | None = None

    def __post_init__(self):
        mid = _clean_text(self.machine_id, "machine_id", max_length=256)
        wname = _clean_text(self.windows_name, "windows_name", max_length=128)
        if self.role not in _VALID_ROLES:
            raise ValueError("member role must be server or client")
        pk = _validate_hex(self.public_key, _HEX_64_RE, "public_key")
        fp = _validate_hex(self.cert_fingerprint, _HEX_64_RE, "cert_fingerprint")
        mac = normalize_mac(self.mac) if self.mac else None
        object.__setattr__(self, "machine_id", mid)
        object.__setattr__(self, "windows_name", wname)
        object.__setattr__(self, "public_key", pk)
        object.__setattr__(self, "cert_fingerprint", fp)
        object.__setattr__(self, "mac", mac)

    def to_dict(self) -> dict:
        data = {
            "machine_id": self.machine_id,
            "windows_name": self.windows_name,
            "role": self.role,
            "public_key": self.public_key,
            "cert_fingerprint": self.cert_fingerprint,
        }
        if self.mac is not None:
            data["mac"] = self.mac
        return data

    @classmethod
    def from_dict(cls, raw) -> ConfiguredMember:
        if not isinstance(raw, dict):
            raise ValueError("configured member must be an object")
        return cls(
            machine_id=raw.get("machine_id"),
            windows_name=raw.get("windows_name"),
            role=raw.get("role"),
            public_key=raw.get("public_key"),
            cert_fingerprint=raw.get("cert_fingerprint"),
            mac=raw.get("mac"),
        )


@dataclass(frozen=True)
class ConfiguredNetwork:
    network_id: str
    name: str
    network_key: str
    port: int
    members: tuple[ConfiguredMember, ...]
    auto_connect: bool = True
    topology: dict | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self):
        nid = _validate_hex(self.network_id, _HEX_32_RE, "network_id")
        name = _clean_text(self.name, "name", max_length=80)
        key = _validate_hex(self.network_key, _HEX_64_RE, "network_key")
        port = _validate_port(self.port)
        if type(self.auto_connect) is not bool:
            raise ValueError("auto_connect must be a boolean")
        if not isinstance(self.members, (tuple, list)):
            raise ValueError("members must be a sequence")
        members = tuple(
            member if isinstance(member, ConfiguredMember) else ConfiguredMember.from_dict(member)
            for member in self.members
        )
        if not (2 <= len(members) <= MAX_MEMBERS_PER_NETWORK):
            raise ValueError(f"configured network must have 2 to {MAX_MEMBERS_PER_NETWORK} members")
        seen_ids = set()
        servers = 0
        clients = 0
        for member in members:
            if member.machine_id in seen_ids:
                raise ValueError("configured network contains duplicate member machine_id")
            seen_ids.add(member.machine_id)
            if member.role == "server":
                servers += 1
            else:
                clients += 1
        if servers != 1 or not (1 <= clients <= 2):
            raise ValueError("configured network must have exactly 1 server and 1 to 2 clients")
        topology = None
        if self.topology is not None:
            if not isinstance(self.topology, dict):
                raise ValueError("topology must be an object or None")
            if deserialize_topology_for_network(self.topology) is None:
                raise ValueError("topology is invalid")
            topology = json.loads(json.dumps(self.topology))
        created_at = _validate_timestamp(self.created_at, default=0.0)
        updated_at = _validate_timestamp(self.updated_at, default=created_at)

        object.__setattr__(self, "network_id", nid)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "network_key", key)
        object.__setattr__(self, "port", port)
        object.__setattr__(self, "members", members)
        object.__setattr__(self, "topology", topology)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)

    def server_member(self) -> ConfiguredMember:
        return next(member for member in self.members if member.role == "server")

    def client_members(self) -> tuple[ConfiguredMember, ...]:
        return tuple(member for member in self.members if member.role == "client")

    def member_by_id(self, machine_id: str) -> ConfiguredMember | None:
        if not isinstance(machine_id, str):
            return None
        target = machine_id.strip()
        for member in self.members:
            if member.machine_id == target:
                return member
        return None

    def local_role(self, machine_id: str) -> str | None:
        member = self.member_by_id(machine_id)
        return None if member is None else member.role

    def peer_members(self, machine_id: str) -> tuple[ConfiguredMember, ...]:
        target = machine_id.strip() if isinstance(machine_id, str) else ""
        return tuple(member for member in self.members if member.machine_id != target)

    def short_fingerprint(self) -> str:
        digest = hashlib.sha256(
            f"{self.network_id}:{self.network_key}".encode("utf-8")
        ).hexdigest().upper()
        return f"{digest[:4]}-{digest[4:8]}"

    def member_id_set(self) -> frozenset[str]:
        return frozenset(member.machine_id for member in self.members)

    def to_dict(self) -> dict:
        data = {
            "schema_version": SCHEMA_VERSION,
            "network_id": self.network_id,
            "name": self.name,
            "network_key": self.network_key,
            "port": self.port,
            "auto_connect": self.auto_connect,
            "members": [member.to_dict() for member in self.members],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.topology is not None:
            data["topology"] = json.loads(json.dumps(self.topology))
        return data

    @classmethod
    def from_dict(cls, raw) -> ConfiguredNetwork:
        if not isinstance(raw, dict):
            raise ValueError("configured network must be an object")
        version = raw.get("schema_version", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise ValueError("unsupported configured network schema version")
        return cls(
            network_id=raw.get("network_id"),
            name=raw.get("name"),
            network_key=raw.get("network_key"),
            port=raw.get("port"),
            members=raw.get("members"),
            auto_connect=raw.get("auto_connect", True),
            topology=raw.get("topology"),
            created_at=raw.get("created_at", 0.0),
            updated_at=raw.get("updated_at", 0.0),
        )


# ---------------------------------------------------------------------------
# Blinded, replay-proof UDP presence packets (<= 512 bytes)
# ---------------------------------------------------------------------------

def _challenge_sig_message(nonce: str, peer_nonce: str, port: int, ready: bool) -> bytes:
    return _canonical_json({
        "domain": "conduit-cn-challenge-v1",
        "nonce": _validate_hex(nonce, _NONCE_RE, "nonce"),
        "peer_nonce": _validate_hex(peer_nonce, _NONCE_RE, "peer_nonce"),
        "port": _validate_port(port),
        "ready": bool(ready),
    })


def _confirm_sig_message(nonce: str, peer_nonce: str, port: int) -> bytes:
    return _canonical_json({
        "domain": "conduit-cn-confirm-v1",
        "nonce": _validate_hex(nonce, _NONCE_RE, "nonce"),
        "peer_nonce": _validate_hex(peer_nonce, _NONCE_RE, "peer_nonce"),
        "port": _validate_port(port),
    })


def build_announce_packet(network: ConfiguredNetwork, local_machine_id: str) -> tuple[bytes, str]:
    nonce = secrets.token_hex(16)
    packet = {
        "t": "conduit_cn_announce",
        "n": nonce,
        "nt": derive_net_tag(network.network_key, nonce),
        "mt": derive_member_tag(network.network_key, nonce, local_machine_id),
        "p": network.port,
    }
    return _seal_cn_packet(network, packet), nonce


def verify_announce_packet(data: bytes, networks, local_machine_id: str):
    """Return ``(network, sender_member, nonce)`` or ``None`` if unrecognized."""
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_PACKET_BYTES:
        return None
    for network in networks:
        msg = _open_cn_packet(network, data)
        if msg is None or msg.get("t") != "conduit_cn_announce":
            continue
        nonce = msg.get("n")
        net_tag = msg.get("nt")
        mem_tag = msg.get("mt")
        port = msg.get("p")
        if (
            not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce)
            or not isinstance(net_tag, str) or not _HEX_32_RE.fullmatch(net_tag)
            or not isinstance(mem_tag, str) or not _HEX_32_RE.fullmatch(mem_tag)
        ):
            continue
        try:
            port = _validate_port(port)
        except ValueError:
            continue
        if network.port != port:
            continue
        local_role = network.local_role(local_machine_id)
        if local_role is None:
            continue
        nonce_lower = nonce.lower()
        net_tag_lower = net_tag.lower()
        mem_tag_lower = mem_tag.lower()
        expected_net = derive_net_tag(network.network_key, nonce_lower)
        if not hmac.compare_digest(net_tag_lower, expected_net):
            continue
        for member in network.peer_members(local_machine_id):
            if member.role == local_role:
                continue
            expected_mem = derive_member_tag(network.network_key, nonce_lower, member.machine_id)
            if hmac.compare_digest(mem_tag_lower, expected_mem):
                return network, member, nonce_lower
    return None


def build_challenge_packet(
    network: ConfiguredNetwork,
    local_machine_id: str,
    private_key: Ed25519PrivateKey,
    *,
    peer_nonce: str,
    ready: bool = False,
) -> tuple[bytes, str]:
    nonce = secrets.token_hex(16)
    peer_nonce_norm = _validate_hex(peer_nonce, _NONCE_RE, "peer_nonce")
    sig = sign_bytes(private_key, _challenge_sig_message(nonce, peer_nonce_norm, network.port, ready))
    packet = {
        "t": "conduit_cn_challenge",
        "n": nonce,
        "pn": peer_nonce_norm,
        "nt": derive_net_tag(network.network_key, nonce),
        "mt": derive_member_tag(network.network_key, nonce, local_machine_id),
        "p": network.port,
        "r": 1 if ready else 0,
        "s": sig,
    }
    return _seal_cn_packet(network, packet), nonce


def verify_challenge_packet(data: bytes, network: ConfiguredNetwork, expected_peer_nonce: str, local_machine_id: str):
    """Return ``(peer_member, challenge_nonce, ready)`` or ``None`` if invalid."""
    msg = _open_cn_packet(network, data)
    if msg is None or msg.get("t") != "conduit_cn_challenge":
        return None
    nonce = msg.get("n")
    peer_nonce = msg.get("pn")
    net_tag = msg.get("nt")
    mem_tag = msg.get("mt")
    port = msg.get("p")
    ready_raw = msg.get("r", 0)
    sig = msg.get("s")
    if (
        not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce)
        or not isinstance(peer_nonce, str) or not _NONCE_RE.fullmatch(peer_nonce)
        or not isinstance(net_tag, str) or not _HEX_32_RE.fullmatch(net_tag)
        or not isinstance(mem_tag, str) or not _HEX_32_RE.fullmatch(mem_tag)
        or not isinstance(sig, str)
        or ready_raw not in (0, 1, False, True)
    ):
        return None
    if port != network.port:
        return None
    if not hmac.compare_digest(peer_nonce.lower(), expected_peer_nonce.lower()):
        return None
    nonce_lower = nonce.lower()
    expected_net = derive_net_tag(network.network_key, nonce_lower)
    if not hmac.compare_digest(net_tag.lower(), expected_net):
        return None
    local_role = network.local_role(local_machine_id)
    if local_role is None:
        return None
    matched = None
    mem_tag_lower = mem_tag.lower()
    for member in network.peer_members(local_machine_id):
        if member.role == local_role:
            continue
        expected_mem = derive_member_tag(network.network_key, nonce_lower, member.machine_id)
        if hmac.compare_digest(mem_tag_lower, expected_mem):
            matched = member
            break
    if matched is None:
        return None
    ready = bool(ready_raw)
    signed_msg = _challenge_sig_message(nonce_lower, expected_peer_nonce.lower(), network.port, ready)
    if not verify_signature(matched.public_key, sig, signed_msg):
        return None
    return matched, nonce_lower, ready


def build_confirm_packet(
    network: ConfiguredNetwork,
    local_machine_id: str,
    private_key: Ed25519PrivateKey,
    *,
    peer_nonce: str,
) -> tuple[bytes, str]:
    nonce = secrets.token_hex(16)
    peer_nonce_norm = _validate_hex(peer_nonce, _NONCE_RE, "peer_nonce")
    sig = sign_bytes(private_key, _confirm_sig_message(nonce, peer_nonce_norm, network.port))
    packet = {
        "t": "conduit_cn_confirm",
        "n": nonce,
        "pn": peer_nonce_norm,
        "nt": derive_net_tag(network.network_key, nonce),
        "mt": derive_member_tag(network.network_key, nonce, local_machine_id),
        "p": network.port,
        "s": sig,
    }
    return _seal_cn_packet(network, packet), nonce


def verify_confirm_packet(data: bytes, network: ConfiguredNetwork, expected_peer_nonce: str, expected_member: ConfiguredMember):
    """Return ``True`` only when the challenged peer proves possession of its Ed25519 private key."""
    msg = _open_cn_packet(network, data)
    if msg is None or msg.get("t") != "conduit_cn_confirm":
        return False
    nonce = msg.get("n")
    peer_nonce = msg.get("pn")
    net_tag = msg.get("nt")
    mem_tag = msg.get("mt")
    port = msg.get("p")
    sig = msg.get("s")
    if (
        not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce)
        or not isinstance(peer_nonce, str) or not _NONCE_RE.fullmatch(peer_nonce)
        or not isinstance(net_tag, str) or not _HEX_32_RE.fullmatch(net_tag)
        or not isinstance(mem_tag, str) or not _HEX_32_RE.fullmatch(mem_tag)
        or not isinstance(sig, str)
    ):
        return False
    if port != network.port:
        return False
    if not hmac.compare_digest(peer_nonce.lower(), expected_peer_nonce.lower()):
        return False
    nonce_lower = nonce.lower()
    if not hmac.compare_digest(net_tag.lower(), derive_net_tag(network.network_key, nonce_lower)):
        return False
    expected_mem = derive_member_tag(network.network_key, nonce_lower, expected_member.machine_id)
    if not hmac.compare_digest(mem_tag.lower(), expected_mem):
        return False
    signed_msg = _confirm_sig_message(nonce_lower, expected_peer_nonce.lower(), network.port)
    return verify_signature(expected_member.public_key, sig, signed_msg)


# ---------------------------------------------------------------------------
# DPAPI-encrypted persistent store
# ---------------------------------------------------------------------------

class ConfiguredNetworkStore:
    """Thread-safe DPAPI-encrypted store for signing key, configured networks, and launch triggers."""

    def __init__(self, root=None, protector=None):
        self.root = Path(root or DEFAULT_CONFIGURED_NETWORKS_ROOT).resolve()
        self.protector = protector or WindowsDataProtector()
        self.signing_key_path = self.root / "signing_key.dpapi"
        self.networks_path = self.root / "networks.dpapi"
        self.trigger_path = self.root / "autostart_trigger.dpapi"
        self.manual_disconnect_path = self.root / "manual_disconnect.json"
        self._lock = threading.RLock()

    def load_or_create_signing_key(self) -> tuple[Ed25519PrivateKey, str]:
        with self._lock:
            if self.signing_key_path.exists():
                try:
                    raw = self.protector.unprotect(self.signing_key_path.read_bytes())
                    if len(raw) != 32:
                        raise ValueError("invalid signing key length")
                    private_key = Ed25519PrivateKey.from_private_bytes(raw)
                    return private_key, public_key_hex_from_private_key(private_key)
                except Exception as error:
                    logger.warning(
                        "Configured-network signing key was unreadable; regenerating (%s)",
                        error_name(error),
                    )
            private_key, public_key_hex = generate_signing_keypair()
            raw = private_key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
            _atomic_write(self.signing_key_path, self.protector.protect(raw))
            return private_key, public_key_hex

    def load_networks(self) -> list[ConfiguredNetwork]:
        with self._lock:
            if not self.networks_path.exists():
                return []
            try:
                blob = self.networks_path.read_bytes()
                if len(blob) > MAX_STORE_FILE_BYTES:
                    raise ValueError("configured networks store exceeds limit")
                decoded = self.protector.unprotect(blob)
                payload = json.loads(decoded.decode("utf-8"))
                if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
                    raise ValueError("invalid configured networks schema")
                raw_items = payload.get("networks", [])
                if not isinstance(raw_items, list):
                    return []
                networks = []
                for item in raw_items[:MAX_CONFIGURED_NETWORKS]:
                    try:
                        networks.append(ConfiguredNetwork.from_dict(item))
                    except ValueError as error:
                        logger.debug("Skipping invalid configured network entry (%s)", error_name(error))
                return networks
            except Exception as error:
                logger.error("Could not load configured networks (%s)", error_name(error))
                return []

    def save_networks(self, networks) -> None:
        with self._lock:
            validated = []
            seen_ids = set()
            for item in networks:
                net = item if isinstance(item, ConfiguredNetwork) else ConfiguredNetwork.from_dict(item)
                if net.network_id in seen_ids:
                    continue
                seen_ids.add(net.network_id)
                validated.append(net)
                if len(validated) >= MAX_CONFIGURED_NETWORKS:
                    break
            payload = {
                "schema_version": SCHEMA_VERSION,
                "networks": [net.to_dict() for net in validated],
            }
            encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            _atomic_write(self.networks_path, self.protector.protect(encoded))

    def upsert_network(self, network: ConfiguredNetwork) -> ConfiguredNetwork:
        with self._lock:
            now = time.time()
            target_member_ids = network.member_id_set()
            existing = self.load_networks()
            kept = []
            replaced_created_at = None
            for item in existing:
                if item.network_id == network.network_id or item.member_id_set() == target_member_ids:
                    replaced_created_at = item.created_at or replaced_created_at
                    continue
                kept.append(item)
            created_at = network.created_at or replaced_created_at or now
            stored = replace(network, created_at=created_at, updated_at=now)
            self.save_networks([stored] + kept[: MAX_CONFIGURED_NETWORKS - 1])
            return stored

    def remove_network(self, network_id: str) -> bool:
        with self._lock:
            target = (network_id or "").strip().lower()
            existing = self.load_networks()
            kept = [item for item in existing if item.network_id != target]
            if len(kept) == len(existing):
                return False
            self.save_networks(kept)
            if _HEX_32_RE.fullmatch(target):
                self.clear_manual_disconnect(target)
            return True

    def set_auto_connect(self, network_id: str, enabled: bool) -> bool:
        with self._lock:
            target = (network_id or "").strip().lower()
            existing = self.load_networks()
            updated = []
            changed = False
            for item in existing:
                if item.network_id == target:
                    updated.append(replace(item, auto_connect=bool(enabled), updated_at=time.time()))
                    changed = True
                else:
                    updated.append(item)
            if changed:
                self.save_networks(updated)
                if enabled and _HEX_32_RE.fullmatch(target):
                    self.clear_manual_disconnect(target)
            return changed

    def rename_network(self, network_id: str, new_name: str) -> bool:
        cleaned = _clean_text(new_name, "name", max_length=80)
        with self._lock:
            target = (network_id or "").strip().lower()
            existing = self.load_networks()
            updated = []
            changed = False
            for item in existing:
                if item.network_id == target:
                    updated.append(replace(item, name=cleaned, updated_at=time.time()))
                    changed = True
                else:
                    updated.append(item)
            if changed:
                self.save_networks(updated)
            return changed

    def update_topology(self, network_id: str, topology) -> bool:
        serialized = serialize_topology_for_network(topology)
        with self._lock:
            target = (network_id or "").strip().lower()
            existing = self.load_networks()
            updated = []
            changed = False
            for item in existing:
                if item.network_id == target:
                    updated.append(replace(item, topology=serialized, updated_at=time.time()))
                    changed = True
                else:
                    updated.append(item)
            if changed:
                self.save_networks(updated)
            return changed

    def update_member_name(self, network_id: str, machine_id: str, windows_name: str) -> bool:
        cleaned = _clean_text(windows_name, "windows_name", max_length=128)
        with self._lock:
            target = (network_id or "").strip().lower()
            existing = self.load_networks()
            updated = []
            changed = False
            for item in existing:
                if item.network_id != target:
                    updated.append(item)
                    continue
                new_members = []
                member_changed = False
                for member in item.members:
                    if member.machine_id == machine_id and member.windows_name != cleaned:
                        new_members.append(replace(member, windows_name=cleaned))
                        member_changed = True
                    else:
                        new_members.append(member)
                if member_changed:
                    updated.append(replace(item, members=tuple(new_members), updated_at=time.time()))
                    changed = True
                else:
                    updated.append(item)
            if changed:
                self.save_networks(updated)
            return changed

    def update_member_metadata(
        self,
        network_id: str,
        machine_id: str,
        *,
        windows_name: str | None = None,
        mac: str | None = None,
    ) -> bool:
        cleaned_name = None
        if isinstance(windows_name, str) and windows_name.strip():
            cleaned_name = _clean_text(windows_name, "windows_name", max_length=128)
        cleaned_mac = normalize_mac(mac) if mac is not None else None
        if cleaned_name is None and cleaned_mac is None:
            return False
        with self._lock:
            target = (network_id or "").strip().lower()
            existing = self.load_networks()
            updated = []
            changed = False
            for item in existing:
                if item.network_id != target:
                    updated.append(item)
                    continue
                new_members = []
                member_changed = False
                for member in item.members:
                    if member.machine_id == machine_id:
                        next_name = cleaned_name if cleaned_name is not None else member.windows_name
                        next_mac = cleaned_mac if cleaned_mac is not None else member.mac
                        if next_name != member.windows_name or next_mac != member.mac:
                            new_members.append(replace(member, windows_name=next_name, mac=next_mac))
                            member_changed = True
                        else:
                            new_members.append(member)
                    else:
                        new_members.append(member)
                if member_changed:
                    updated.append(replace(item, members=tuple(new_members), updated_at=time.time()))
                    changed = True
                else:
                    updated.append(item)
            if changed:
                self.save_networks(updated)
            return changed

    def find_network(self, network_id: str) -> ConfiguredNetwork | None:
        if not isinstance(network_id, str):
            return None
        target = network_id.strip().lower()
        for item in self.load_networks():
            if item.network_id == target:
                return item
        return None

    def find_matching_network(
        self,
        local_machine_id: str,
        peer_machine_ids,
        *,
        port: int | None = None,
    ) -> ConfiguredNetwork | None:
        if not isinstance(local_machine_id, str) or not local_machine_id.strip():
            return None
        members = frozenset(
            mid.strip() for mid in peer_machine_ids if isinstance(mid, str) and mid.strip()
        ) | {local_machine_id.strip()}
        for item in self.load_networks():
            if port is not None and item.port != port:
                continue
            if item.member_id_set() == members:
                return item
        return None

    def find_subset_network(
        self,
        server_machine_id: str,
        peer_machine_ids,
        *,
        port: int | None = None,
    ) -> ConfiguredNetwork | None:
        if not isinstance(server_machine_id, str) or not server_machine_id.strip():
            return None
        server_id = server_machine_id.strip()
        connected_ids = frozenset(
            mid.strip() for mid in peer_machine_ids if isinstance(mid, str) and mid.strip()
        ) | {server_id}
        if len(connected_ids) > MAX_MEMBERS_PER_NETWORK:
            return None
        best = None
        best_key = None
        for item in self.load_networks():
            if port is not None and item.port != port:
                continue
            if item.server_member().machine_id != server_id:
                continue
            member_ids = item.member_id_set()
            if not member_ids.issubset(connected_ids):
                continue
            rank = (member_ids == connected_ids, len(member_ids))
            if best_key is None or rank > best_key:
                best = item
                best_key = rank
        return best

    def write_autostart_trigger(
        self,
        *,
        network_id: str,
        role: str,
        port: int,
        peer_ip: str | None = None,
        peer_machine_id: str | None = None,
        created_at: float | None = None,
    ) -> None:
        if role not in _VALID_ROLES:
            raise ValueError("trigger role must be server or client")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "network_id": _validate_hex(network_id, _HEX_32_RE, "network_id"),
            "role": role,
            "port": _validate_port(port),
            "created_at": _validate_timestamp(created_at),
        }
        if peer_ip is not None:
            cleaned_ip = str(peer_ip).strip()
            if is_lan_ipv4(cleaned_ip) or cleaned_ip == "127.0.0.1":
                payload["peer_ip"] = cleaned_ip
        if isinstance(peer_machine_id, str) and peer_machine_id.strip():
            payload["peer_machine_id"] = peer_machine_id.strip()[:256]
        with self._lock:
            encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            _atomic_write(self.trigger_path, self.protector.protect(encoded))

    def consume_autostart_trigger(self, *, max_age: float = TRIGGER_MAX_AGE_SECONDS) -> dict | None:
        with self._lock:
            if not self.trigger_path.exists():
                return None
            try:
                blob = self.trigger_path.read_bytes()
            except OSError:
                return None
            finally:
                try:
                    self.trigger_path.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                if len(blob) > 16384:
                    return None
                decoded = self.protector.unprotect(blob)
                payload = json.loads(decoded.decode("utf-8"))
                if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
                    return None
                created_at = float(payload["created_at"])
                age = time.time() - created_at
                if age < -5.0 or age > float(max_age):
                    return None
                network_id = _validate_hex(payload.get("network_id"), _HEX_32_RE, "network_id")
                role = payload.get("role")
                if role not in _VALID_ROLES:
                    return None
                port = _validate_port(payload.get("port"))
                result = {
                    "network_id": network_id,
                    "role": role,
                    "port": port,
                    "created_at": created_at,
                }
                peer_ip = payload.get("peer_ip")
                if isinstance(peer_ip, str) and (is_lan_ipv4(peer_ip) or peer_ip == "127.0.0.1"):
                    result["peer_ip"] = peer_ip
                peer_machine_id = payload.get("peer_machine_id")
                if isinstance(peer_machine_id, str) and peer_machine_id.strip():
                    result["peer_machine_id"] = peer_machine_id.strip()[:256]
                return result
            except Exception as error:
                logger.debug("Ignoring invalid autostart trigger (%s)", error_name(error))
                return None

    def _load_manual_disconnect_map_locked(self) -> dict:
        if not self.manual_disconnect_path.exists():
            return {}
        try:
            blob = self.manual_disconnect_path.read_bytes()
            if len(blob) > MAX_MANUAL_DISCONNECT_FILE_BYTES:
                return {}
            raw = json.loads(blob.decode("utf-8"))
            if not isinstance(raw, dict):
                return {}
            cleaned = {}
            for key, value in raw.items():
                if not isinstance(key, str) or not _HEX_32_RE.fullmatch(key.strip()):
                    continue
                if not isinstance(value, dict):
                    continue
                boot_epoch = value.get("boot_epoch")
                network_sig = value.get("network_sig")
                marked_at = value.get("marked_at")
                if (
                    isinstance(boot_epoch, bool) or not isinstance(boot_epoch, (int, float))
                    or not isinstance(network_sig, str) or not network_sig.strip()
                    or isinstance(marked_at, bool) or not isinstance(marked_at, (int, float))
                ):
                    continue
                cleaned[key.strip().lower()] = {
                    "boot_epoch": float(boot_epoch),
                    "network_sig": network_sig.strip(),
                    "marked_at": float(marked_at),
                }
            return cleaned
        except Exception as error:
            logger.debug("Ignoring invalid manual disconnect state (%s)", error_name(error))
            return {}

    def _save_manual_disconnect_map_locked(self, data: dict) -> None:
        if not data:
            try:
                self.manual_disconnect_path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        _atomic_write(self.manual_disconnect_path, _canonical_json(data))

    def mark_manual_disconnect(
        self,
        network_id: str,
        *,
        boot_epoch: float | None = None,
        network_sig: str | None = None,
        marked_at: float | None = None,
    ) -> None:
        target = _validate_hex(network_id, _HEX_32_RE, "network_id")
        entry = {
            "boot_epoch": float(system_boot_epoch() if boot_epoch is None else boot_epoch),
            "network_sig": str(local_network_signature() if network_sig is None else network_sig).strip() or "offline",
            "marked_at": _validate_timestamp(marked_at),
        }
        with self._lock:
            data = self._load_manual_disconnect_map_locked()
            data[target] = entry
            self._save_manual_disconnect_map_locked(data)

    def clear_manual_disconnect(
        self,
        network_id: str | None = None,
        *,
        min_age_seconds: float = 0.0,
        now: float | None = None,
    ) -> bool:
        ref_now = _validate_timestamp(now)
        min_age = max(0.0, float(min_age_seconds))
        target = _validate_hex(network_id, _HEX_32_RE, "network_id") if network_id is not None else None
        with self._lock:
            data = self._load_manual_disconnect_map_locked()
            if not data:
                return False
            if target is not None:
                entry = data.get(target)
                if entry is None:
                    return False
                if min_age > 0.0 and (ref_now - float(entry.get("marked_at", 0.0))) < min_age:
                    return False
                data.pop(target, None)
                self._save_manual_disconnect_map_locked(data)
                return True
            kept = {
                key: entry
                for key, entry in data.items()
                if min_age > 0.0 and (ref_now - float(entry.get("marked_at", 0.0))) < min_age
            }
            if len(kept) == len(data):
                return False
            self._save_manual_disconnect_map_locked(kept)
            return True

    def is_manually_disconnected(
        self,
        network_id: str,
        *,
        boot_epoch: float | None = None,
        network_sig: str | None = None,
    ) -> bool:
        if not isinstance(network_id, str) or not _HEX_32_RE.fullmatch(network_id.strip()):
            return False
        target = network_id.strip().lower()
        with self._lock:
            data = self._load_manual_disconnect_map_locked()
            entry = data.get(target)
            if entry is None:
                return False
            saved_boot = float(entry["boot_epoch"])
            current_boot = float(system_boot_epoch() if boot_epoch is None else boot_epoch)
            if (
                saved_boot > 0.0
                and current_boot > 0.0
                and abs(current_boot - saved_boot) > MANUAL_DISCONNECT_BOOT_TOLERANCE_SECONDS
            ):
                data.pop(target, None)
                self._save_manual_disconnect_map_locked(data)
                return False
            current_sig = str(local_network_signature() if network_sig is None else network_sig).strip() or "offline"
            if current_sig != entry["network_sig"]:
                data.pop(target, None)
                self._save_manual_disconnect_map_locked(data)
                return False
            return True
