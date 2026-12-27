"""Pure validation and layout-inversion helpers for 1-to-1 Server/Client role swap."""

from dataclasses import dataclass
import hmac
import re

from app.display_topology import (
    ActiveTopology,
    DraftTopology,
    MachineDisplayGroup,
    PlacedMachine,
    ValidatedTopology,
)
from app.machine_network import normalize_mac
from app.windows_displays import (
    display_group_from_message,
    display_group_to_message,
)


ROLE_SWAP_REASONS = frozenset((
    "not_one_to_one",
    "busy",
    "invalid_port",
    "no_password",
    "identity_changed",
    "unsupported",
    "cancelled",
    "timeout",
    "disconnected",
))
ROLE_SWAP_PREPARE_TIMEOUT = 5.0
ROLE_SWAP_COMMIT_ACK_TIMEOUT = 1.5
_FINGERPRINT_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class RoleSwapOutcome:
    committed: bool
    reason: str | None = None
    swap_id: str | None = None
    accept: dict | None = None


@dataclass(frozen=True)
class SwapLayoutPlan:
    new_server_id: str
    new_client_id: str
    new_client_placement: tuple[int, int]
    auto_apply: bool
    expected_server_group: MachineDisplayGroup | None = None
    expected_client_group: MachineDisplayGroup | None = None


def normalize_fingerprint(value):
    """Return lowercased 64-character hex SHA-256 fingerprint, or ``None``."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not _FINGERPRINT_RE.fullmatch(stripped):
        return None
    return stripped.lower()


def _is_valid_port(value):
    return type(value) is int and 1 <= value <= 65533


def _clean_identifier(value, field_name, max_length=256):
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_length or any(ch in cleaned for ch in "\r\n\0"):
        raise ValueError(f"{field_name} is invalid")
    return cleaned


def is_one_to_one_server(server):
    """Return the sole ready ClientSession iff server is in a strict 1-to-1 connection."""
    if server is None or not bool(getattr(server, "_running", False)):
        return None
    registry = getattr(server, "session_registry", None)
    if registry is None:
        return None
    if registry.pending_candidate() is not None:
        return None
    active = tuple(registry.active_sessions())
    ready = tuple(registry.ready_sessions())
    if len(active) != 1 or len(ready) != 1:
        return None
    if active[0].session_id != ready[0].session_id:
        return None
    return ready[0]


def invert_one_to_one_topology(topology, new_server_id):
    """Invert a 2-machine topology so ``new_server_id`` is anchored at ``(0, 0)``.

    Translates both machines by ``(-dx, -dy)`` where ``(dx, dy)`` is the new
    server's current grid placement, preserving all relative monitor positions
    and touching edge adjacencies.
    """
    if not isinstance(topology, (ActiveTopology, ValidatedTopology, DraftTopology)):
        raise TypeError("topology must be an ActiveTopology, ValidatedTopology, or DraftTopology")
    new_server_id = _clean_identifier(new_server_id, "new_server_id")
    machines = tuple(topology.machines)
    if len(machines) != 2:
        raise ValueError("role swap requires a topology with exactly two machines")
    by_id = {placed.group.machine_id: placed for placed in machines}
    if len(by_id) != 2:
        raise ValueError("role swap topology contains duplicate machine IDs")
    old_server_id = topology.server_id
    if old_server_id not in by_id or new_server_id not in by_id:
        raise ValueError("role swap machines must match the topology")
    if old_server_id == new_server_id:
        raise ValueError("new_server_id must differ from the current server_id")
    old_server = by_id[old_server_id]
    new_server = by_id[new_server_id]
    if old_server.x != 0 or old_server.y != 0:
        raise ValueError("current server must be anchored at (0, 0)")
    dx, dy = new_server.x, new_server.y
    if type(dx) is not int or type(dy) is not int:
        raise ValueError("machine placements must be integers")
    new_client_placement = (-dx, -dy)
    inverted = DraftTopology(
        server_id=new_server_id,
        machines=(
            PlacedMachine(new_server.group, 0, 0),
            PlacedMachine(old_server.group, -dx, -dy),
        ),
    )
    result = inverted.validate()
    if not result.is_valid:
        codes = ", ".join(issue.code for issue in result.issues)
        raise ValueError(f"inverted topology is invalid: {codes}")
    return result.validated, new_client_placement


def build_swap_layout_plan(topology, *, new_server_id, auto_apply):
    """Build a serializable SwapLayoutPlan from a valid 2-machine topology."""
    _validated, new_client_placement = invert_one_to_one_topology(topology, new_server_id)
    by_id = {placed.group.machine_id: placed for placed in topology.machines}
    old_server_id = topology.server_id
    return SwapLayoutPlan(
        new_server_id=new_server_id,
        new_client_id=old_server_id,
        new_client_placement=new_client_placement,
        auto_apply=bool(auto_apply),
        expected_server_group=by_id[new_server_id].group,
        expected_client_group=by_id[old_server_id].group,
    )


def swap_layout_plan_to_message(plan):
    """Serialize a SwapLayoutPlan to a JSON-safe dict."""
    if not isinstance(plan, SwapLayoutPlan):
        raise TypeError("plan must be a SwapLayoutPlan")
    if (
        not isinstance(plan.new_client_placement, (tuple, list))
        or len(plan.new_client_placement) != 2
        or any(type(v) is not int for v in plan.new_client_placement)
    ):
        raise ValueError("new_client_placement must be a pair of ints")
    payload = {
        "new_server_id": _clean_identifier(plan.new_server_id, "new_server_id"),
        "new_client_id": _clean_identifier(plan.new_client_id, "new_client_id"),
        "new_client_placement": [plan.new_client_placement[0], plan.new_client_placement[1]],
        "auto_apply": bool(plan.auto_apply),
    }
    if payload["new_server_id"] == payload["new_client_id"]:
        raise ValueError("new_server_id and new_client_id must differ")
    if plan.expected_server_group is not None:
        if plan.expected_server_group.machine_id != payload["new_server_id"]:
            raise ValueError("expected_server_group machine_id mismatch")
        payload["expected_server_group"] = display_group_to_message(plan.expected_server_group)
    if plan.expected_client_group is not None:
        if plan.expected_client_group.machine_id != payload["new_client_id"]:
            raise ValueError("expected_client_group machine_id mismatch")
        payload["expected_client_group"] = display_group_to_message(plan.expected_client_group)
    return payload


def swap_layout_plan_from_message(raw):
    """Strictly parse a serialized SwapLayoutPlan dict."""
    if not isinstance(raw, dict):
        raise ValueError("layout plan must be an object")
    new_server_id = _clean_identifier(raw.get("new_server_id"), "new_server_id")
    new_client_id = _clean_identifier(raw.get("new_client_id"), "new_client_id")
    if new_server_id == new_client_id:
        raise ValueError("new_server_id and new_client_id must differ")
    raw_placement = raw.get("new_client_placement")
    if (
        not isinstance(raw_placement, (list, tuple))
        or len(raw_placement) != 2
        or any(type(v) is not int for v in raw_placement)
    ):
        raise ValueError("new_client_placement must be a pair of ints")
    auto_apply = raw.get("auto_apply")
    if type(auto_apply) is not bool:
        raise ValueError("auto_apply must be a boolean")

    expected_server_group = None
    if raw.get("expected_server_group") is not None:
        expected_server_group = display_group_from_message(raw["expected_server_group"])
        if expected_server_group.machine_id != new_server_id:
            raise ValueError("expected_server_group machine_id mismatch")

    expected_client_group = None
    if raw.get("expected_client_group") is not None:
        expected_client_group = display_group_from_message(raw["expected_client_group"])
        if expected_client_group.machine_id != new_client_id:
            raise ValueError("expected_client_group machine_id mismatch")

    return SwapLayoutPlan(
        new_server_id=new_server_id,
        new_client_id=new_client_id,
        new_client_placement=(raw_placement[0], raw_placement[1]),
        auto_apply=auto_apply,
        expected_server_group=expected_server_group,
        expected_client_group=expected_client_group,
    )


def verify_swap_peer_trust(trust_store, *, host, port, expected_fingerprint, mac=None):
    """Verify no existing pin conflicts with ``expected_fingerprint``.

    Returns ``False`` when an existing MAC or IP trust pin disagrees with the
    fingerprint announced during role swap preparation.
    """
    expected = normalize_fingerprint(expected_fingerprint)
    if expected is None:
        raise ValueError("expected_fingerprint must be 64 hexadecimal characters")
    if not _is_valid_port(port):
        raise ValueError("port must be an integer between 1 and 65533")
    norm_mac = normalize_mac(mac) if mac is not None else None
    if norm_mac is not None:
        mac_peer = trust_store.mac_peer_id(norm_mac, port)
        pinned_mac = trust_store.load(mac_peer)
        if pinned_mac is not None and not hmac.compare_digest(pinned_mac.lower(), expected):
            return False
    if isinstance(host, str) and host.strip():
        ip_peer = trust_store.peer_id(host.strip(), port)
        pinned_ip = trust_store.load(ip_peer)
        if pinned_ip is not None and not hmac.compare_digest(pinned_ip.lower(), expected):
            return False
    return True


def validate_role_swap_prepare(raw):
    """Strictly validate an incoming ``role_swap_prepare`` control message."""
    if not isinstance(raw, dict):
        raise ValueError("role_swap_prepare payload must be an object")
    swap_id = _clean_identifier(raw.get("swap_id"), "swap_id", max_length=128)
    server_machine_id = _clean_identifier(raw.get("server_machine_id"), "server_machine_id")
    server_windows_name = _clean_identifier(raw.get("server_windows_name"), "server_windows_name", max_length=128)
    server_port = raw.get("server_port")
    if not _is_valid_port(server_port):
        raise ValueError("server_port must be an integer between 1 and 65533")
    raw_mac = raw.get("server_mac_address")
    server_mac = None
    if raw_mac is not None:
        server_mac = normalize_mac(raw_mac)
        if server_mac is None:
            raise ValueError("server_mac_address is invalid")
    layout = None
    if raw.get("layout") is not None:
        layout = swap_layout_plan_from_message(raw["layout"])
    return {
        "swap_id": swap_id,
        "server_machine_id": server_machine_id,
        "server_windows_name": server_windows_name,
        "server_port": server_port,
        "server_mac_address": server_mac,
        "layout": layout,
    }


def validate_role_swap_accept(raw, *, expected_swap_id=None):
    """Strictly validate an incoming ``role_swap_accept`` control message."""
    if not isinstance(raw, dict):
        raise ValueError("role_swap_accept payload must be an object")
    swap_id = _clean_identifier(raw.get("swap_id"), "swap_id", max_length=128)
    if expected_swap_id is not None and swap_id != expected_swap_id:
        raise ValueError("swap_id does not match active role swap")
    server_port = raw.get("server_port")
    if not _is_valid_port(server_port):
        raise ValueError("server_port must be an integer between 1 and 65533")
    server_fingerprint = normalize_fingerprint(raw.get("server_fingerprint"))
    if server_fingerprint is None:
        raise ValueError("server_fingerprint must be 64 hexadecimal characters")
    server_machine_id = _clean_identifier(raw.get("server_machine_id"), "server_machine_id")
    server_windows_name = _clean_identifier(raw.get("server_windows_name"), "server_windows_name", max_length=128)
    raw_mac = raw.get("server_mac_address")
    server_mac = None
    if raw_mac is not None:
        server_mac = normalize_mac(raw_mac)
        if server_mac is None:
            raise ValueError("server_mac_address is invalid")
    return {
        "swap_id": swap_id,
        "server_port": server_port,
        "server_fingerprint": server_fingerprint,
        "server_machine_id": server_machine_id,
        "server_windows_name": server_windows_name,
        "server_mac_address": server_mac,
    }
