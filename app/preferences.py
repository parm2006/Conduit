"""Non-secret local Conduit UI preferences."""

import json
import ipaddress
import logging
import os
from pathlib import Path
import re
import uuid

from app.machine_network import normalize_mac
from app.safe_errors import error_name
from app.ports import DEFAULT_BASE_PORT
from app.display_topology import (
    Display,
    DraftTopology,
    MachineDisplayGroup,
    NativeRect,
    PlacedMachine,
)


logger = logging.getLogger(__name__)
VALID_ROLES = frozenset(("server", "client"))
VALID_CLIENT_POSITIONS = frozenset(("top", "left", "right", "bottom"))
TOPOLOGY_SCHEMA_VERSION = 1
MAX_SAVED_MACHINES_PER_ROLE = 16
_FINGERPRINT_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


def _validated_successful_host(ip, port):
    try:
        address = ipaddress.IPv4Address(str(ip).strip()).compressed
        parsed_port = int(port)
    except (ipaddress.AddressValueError, TypeError, ValueError) as error:
        raise ValueError("host must contain a valid IPv4 address and port") from error
    if isinstance(port, bool) or not (1 <= parsed_port <= 65533):
        raise ValueError("host port must be between 1 and 65533")
    return {"ip": address, "port": parsed_port}


def _clean_machine_name(name, fallback_ip):
    if isinstance(name, str):
        cleaned = re.sub(r"[\r\n\0]+", " ", name).strip()[:128]
        if cleaned:
            return cleaned
    return fallback_ip


def _validated_saved_machine(raw, *, allow_fallback_name=True):
    if not isinstance(raw, dict):
        raise ValueError("saved machine must be an object")
    role = raw.get("role")
    if role not in VALID_ROLES:
        raise ValueError("saved machine role must be server or client")
    try:
        ip_value = raw.get("ip")
        if not isinstance(ip_value, str):
            raise ValueError("ip must be a string")
        address = ipaddress.IPv4Address(ip_value.strip()).compressed
    except (ipaddress.AddressValueError, TypeError, ValueError) as error:
        raise ValueError("saved machine must contain a valid IPv4 address") from error

    raw_mac = raw.get("mac")
    if raw_mac in (None, ""):
        mac = None
    else:
        mac = normalize_mac(raw_mac)
        if mac is None:
            raise ValueError("saved machine MAC address is invalid")

    raw_port = raw.get("port")
    if raw_port is None:
        if role == "server":
            raise ValueError("saved server must contain a valid port")
        parsed_port = None
    else:
        if isinstance(raw_port, bool):
            raise ValueError("port must be between 1 and 65533")
        try:
            parsed_port = int(raw_port)
        except (TypeError, ValueError) as error:
            raise ValueError("port must be between 1 and 65533") from error
        if not (1 <= parsed_port <= 65533):
            raise ValueError("port must be between 1 and 65533")

    raw_machine_id = raw.get("machine_id")
    if raw_machine_id in (None, ""):
        machine_id = None
    elif isinstance(raw_machine_id, str) and len(raw_machine_id.strip()) <= 256:
        machine_id = raw_machine_id.strip() or None
    else:
        raise ValueError("saved machine identifier is invalid")

    raw_fp = raw.get("fingerprint")
    if raw_fp in (None, ""):
        fingerprint = None
    elif isinstance(raw_fp, str) and _FINGERPRINT_PATTERN.fullmatch(raw_fp.strip()):
        fingerprint = raw_fp.strip().lower()
    else:
        raise ValueError("saved machine fingerprint is invalid")

    raw_name = raw.get("name")
    name = _clean_machine_name(raw_name, address) if allow_fallback_name else (
        _clean_machine_name(raw_name, "") if isinstance(raw_name, str) and raw_name.strip() else None
    )
    return {
        "role": role,
        "mac": mac,
        "name": name,
        "ip": address,
        "port": parsed_port,
        "machine_id": machine_id,
        "fingerprint": fingerprint,
    }


class UserPreferences:
    def __init__(self, root=None):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Conduit"
        self.root = Path(root or base).resolve()
        self.path = self.root / "preferences.json"

    def video_options(self):
        values = self._load_values().get('video', {})
        if not isinstance(values, dict):
            values = {}
        rate = values.get('bitrate_kbps')
        return values.get('client_cursor') is True, rate if rate in (8000, 14000, 22000) else 14000

    def video_compatibility(self):
        values = self._load_values().get('video', {})
        return isinstance(values, dict) and values.get('compatibility') is True

    def save_video_options(self, client_cursor, bitrate, compatibility=False):
        if type(client_cursor) is not bool or bitrate not in (8000, 14000, 22000):
            raise ValueError('Invalid video options')
        self._save_value('video', {'client_cursor': client_cursor, 'bitrate_kbps': bitrate,
                                   'compatibility': compatibility is True})

    def load_role(self):
        role = self._load_values().get("last_successful_role")
        return role if role in VALID_ROLES else None

    def load_client_position(self):
        position = self._load_values().get("client_position")
        return position if position in VALID_CLIENT_POSITIONS else "right"

    def load_server_port(self):
        try:
            port = int(
                self._load_values().get("server_port", DEFAULT_BASE_PORT)
            )
            return port if 1 <= port <= 65533 else DEFAULT_BASE_PORT
        except (TypeError, ValueError):
            return DEFAULT_BASE_PORT

    def save_role(self, role):
        if role not in VALID_ROLES:
            raise ValueError("role must be server or client")
        self._save_value("last_successful_role", role)

    def save_client_position(self, position):
        if position not in VALID_CLIENT_POSITIONS:
            raise ValueError("client position must be top, left, right, or bottom")
        self._save_value("client_position", position)

    def save_server_port(self, port):
        try:
            val = int(port)
            if not (1 <= val <= 65533):
                raise ValueError("port must be between 1 and 65533")
            self._save_value("server_port", val)
        except (TypeError, ValueError) as error:
            raise ValueError(
                "port must be an integer between 1 and 65533"
            ) from error

    def save_active_topology(self, topology):
        if topology is None:
            self._save_value("active_topology", None)
            return
        machines = []
        for placed in topology.machines:
            displays = []
            for display in placed.group.displays:
                displays.append(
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
                )
            machines.append(
                {
                    "machine_id": placed.group.machine_id,
                    "windows_name": placed.group.windows_name,
                    "x": placed.x,
                    "y": placed.y,
                    "displays": displays,
                }
            )
        self._save_value(
            "active_topology",
            {
                "schema_version": TOPOLOGY_SCHEMA_VERSION,
                "activation_version": topology.version,
                "server_id": topology.server_id,
                "machines": machines,
            },
        )

    def load_active_topology(self):
        stored = self._load_values().get("active_topology")
        if stored is None:
            return None
        try:
            if stored["schema_version"] != TOPOLOGY_SCHEMA_VERSION:
                return None
            activation_version = stored["activation_version"]
            if type(activation_version) is not int or activation_version < 0:
                return None
            machines = []
            for machine in stored["machines"]:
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
                machines.append(
                    PlacedMachine(group, x=machine["x"], y=machine["y"])
                )
            result = DraftTopology(
                server_id=stored["server_id"],
                machines=tuple(machines),
            ).validate()
            if not result.is_valid:
                return None
            return result.validated.activate(activation_version)
        except Exception as error:
            logger.error("Could not load Conduit topology (%s)", error_name(error))
            return None

    def load_or_seed_draft(self, server_group, client_group=None):
        active = self.load_active_topology()
        if active is not None:
            return DraftTopology(
                server_id=active.server_id,
                machines=active.machines,
            )
        machines = [PlacedMachine(server_group, x=0, y=0)]
        if client_group is not None:
            positions = {
                "right": (1, 0),
                "left": (-1, 0),
                "top": (0, -1),
                "bottom": (0, 1),
            }
            x, y = positions[self.load_client_position()]
            machines.append(PlacedMachine(client_group, x=x, y=y))
        return DraftTopology(
            server_id=server_group.machine_id,
            machines=tuple(machines),
        )

    def load_successful_hosts(self):
        stored = self._load_values().get("successful_hosts", [])
        if not isinstance(stored, list):
            return []
        for value in stored:
            if not isinstance(value, dict):
                continue
            try:
                host = _validated_successful_host(
                    value.get("ip"),
                    value.get("port"),
                )
            except ValueError:
                continue
            return [host]
        return []

    def save_successful_host(self, ip, port):
        self._save_value("successful_hosts", [_validated_successful_host(ip, port)])

    def _all_saved_machines(self):
        stored = self._load_values().get("saved_machines", [])
        if not isinstance(stored, list):
            return []
        result = []
        per_role = {"server": 0, "client": 0}
        for entry in stored:
            try:
                validated = _validated_saved_machine(entry)
            except ValueError:
                continue
            role = validated["role"]
            if per_role[role] >= MAX_SAVED_MACHINES_PER_ROLE:
                continue
            per_role[role] += 1
            result.append(validated)
        return result

    def load_saved_machines(self, role=None):
        if role is not None and role not in VALID_ROLES:
            raise ValueError("role must be server or client")
        entries = self._all_saved_machines()
        if role is None:
            return entries
        return [entry for entry in entries if entry["role"] == role]

    def save_machine(
        self,
        role,
        *,
        mac=None,
        name=None,
        ip,
        port=None,
        machine_id=None,
        fingerprint=None,
    ):
        candidate = _validated_saved_machine(
            {
                "role": role,
                "mac": mac,
                "name": name,
                "ip": ip,
                "port": port,
                "machine_id": machine_id,
                "fingerprint": fingerprint,
            },
            allow_fallback_name=False,
        )
        all_entries = self._all_saved_machines()
        same_role = [entry for entry in all_entries if entry["role"] == role]
        other_role = [entry for entry in all_entries if entry["role"] != role]

        matched_index = None
        if candidate["mac"] is not None:
            for idx, entry in enumerate(same_role):
                if entry.get("mac") == candidate["mac"]:
                    matched_index = idx
                    break
        if matched_index is None and candidate["machine_id"] is not None:
            for idx, entry in enumerate(same_role):
                if entry.get("machine_id") == candidate["machine_id"]:
                    matched_index = idx
                    break
        if matched_index is None:
            for idx, entry in enumerate(same_role):
                if entry.get("mac") is None and entry.get("ip") == candidate["ip"]:
                    matched_index = idx
                    break

        existing = same_role.pop(matched_index) if matched_index is not None else {}
        resolved_name = candidate["name"]
        if not resolved_name:
            prev_name = existing.get("name")
            resolved_name = prev_name if prev_name else candidate["ip"]
        merged = {
            "role": role,
            "mac": candidate["mac"] or existing.get("mac"),
            "name": resolved_name,
            "ip": candidate["ip"],
            "port": candidate["port"] if candidate["port"] is not None else existing.get("port"),
            "machine_id": candidate["machine_id"] or existing.get("machine_id"),
            "fingerprint": candidate["fingerprint"] or existing.get("fingerprint"),
        }
        updated_role = [merged] + same_role[:MAX_SAVED_MACHINES_PER_ROLE - 1]
        self._save_value("saved_machines", updated_role + other_role)
        return dict(merged)

    def find_saved_machine(
        self,
        role,
        *,
        mac=None,
        name=None,
        ip=None,
        machine_id=None,
    ):
        entries = self.load_saved_machines(role)
        norm_mac = normalize_mac(mac) if mac else None
        if norm_mac is not None:
            for entry in entries:
                if entry.get("mac") == norm_mac:
                    return entry
        if isinstance(machine_id, str) and machine_id.strip():
            target_id = machine_id.strip()
            for entry in entries:
                if entry.get("machine_id") == target_id:
                    return entry
        if isinstance(name, str) and name.strip():
            target_name = name.strip().casefold()
            for entry in entries:
                if (entry.get("name") or "").casefold() == target_name:
                    return entry
        if isinstance(ip, str) and ip.strip():
            try:
                target_ip = ipaddress.IPv4Address(ip.strip()).compressed
            except ipaddress.AddressValueError:
                target_ip = None
            if target_ip is not None:
                for entry in entries:
                    if entry.get("ip") == target_ip:
                        return entry
        return None

    def remove_saved_machine(self, role, *, mac=None, ip=None, machine_id=None):
        if role not in VALID_ROLES:
            raise ValueError("role must be server or client")
        norm_mac = normalize_mac(mac) if mac else None
        norm_id = machine_id.strip() if isinstance(machine_id, str) and machine_id.strip() else None
        try:
            norm_ip = ipaddress.IPv4Address(ip.strip()).compressed if isinstance(ip, str) and ip.strip() else None
        except ipaddress.AddressValueError:
            norm_ip = None

        all_entries = self._all_saved_machines()
        kept = []
        removed = False
        for entry in all_entries:
            if entry["role"] == role and (
                (norm_mac is not None and entry.get("mac") == norm_mac)
                or (norm_id is not None and entry.get("machine_id") == norm_id)
                or (norm_ip is not None and entry.get("ip") == norm_ip)
            ):
                removed = True
                continue
            kept.append(entry)
        if removed:
            self._save_value("saved_machines", kept)
        return removed

    def _load_values(self):
        if not self.path.exists():
            return {}
        try:
            values = json.loads(self.path.read_text(encoding="utf-8"))
            return values if isinstance(values, dict) else {}
        except Exception as error:
            logger.error("Could not load Conduit preferences (%s)", error_name(error))
            return {}

    def _save_value(self, key, value):
        self.root.mkdir(parents=True, exist_ok=True)
        values = self._load_values()
        values[key] = value
        payload = json.dumps(values, separators=(",", ":"))
        temporary = self.path.with_name(
            f".{self.path.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


def _rect_values(rect):
    return [rect.left, rect.top, rect.right, rect.bottom]
