# TEMPORARY DEBUG INSTRUMENTATION: remove after role-swap / cursor diagnosis
"""Temporary peer log bundling, exchange on disconnect, and Win32 diag helpers."""

import base64
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import uuid
import zlib
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_CONDUIT_LOG_BYTES = 2 * 1024 * 1024
MAX_LAUNCHER_LOG_BYTES = 512 * 1024
MAX_DECOMPRESSED_BYTES = 16 * 1024 * 1024
DEFAULT_PREAMBLE_BYTES = 16 * 1024


def default_log_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Conduit"


def default_conduit_log_path(log_root=None) -> Path:
    root = Path(log_root) if log_root is not None else default_log_root()
    return root / "conduit.log"


def default_peer_logs_dir(log_root=None) -> Path:
    root = Path(log_root) if log_root is not None else default_log_root()
    return root / "peer_logs"


def current_log_offset(log_path=None) -> int:
    path = Path(log_path) if log_path is not None else default_conduit_log_path()
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def flush_logging_handlers() -> None:
    seen = set()
    loggers = [logging.getLogger()]
    for obj in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(obj, logging.Logger):
            loggers.append(obj)
    for log_obj in loggers:
        for handler in list(getattr(log_obj, "handlers", ()) or ()):
            hid = id(handler)
            if hid in seen:
                continue
            seen.add(hid)
            try:
                handler.flush()
            except Exception:
                pass


def read_session_log_bytes(
    path,
    start_offset: int = 0,
    preamble_bytes: int = DEFAULT_PREAMBLE_BYTES,
    max_bytes: int = MAX_CONDUIT_LOG_BYTES,
) -> bytes:
    if not path:
        return b""
    file_path = Path(path)
    try:
        size = file_path.stat().st_size
    except OSError:
        return b""
    if size <= 0 or max_bytes <= 0:
        return b""

    try:
        with file_path.open("rb") as fh:
            if start_offset <= 0 or size < start_offset:
                read_from = max(0, size - max_bytes)
                fh.seek(read_from)
                return fh.read(max_bytes)

            read_from = max(0, start_offset - max(0, int(preamble_bytes)))
            fh.seek(read_from)
            data = fh.read()
    except OSError:
        return b""

    if len(data) <= max_bytes:
        return data

    marker = b"\n...[truncated middle of session log]...\n"
    head_len = min(8192, max_bytes // 4)
    tail_len = max(0, max_bytes - head_len - len(marker))
    if tail_len <= 0:
        return data[-max_bytes:]
    return data[:head_len] + marker + data[-tail_len:]


def find_latest_launcher_logs(search_root=None) -> tuple[Path | None, Path | None]:
    if search_root is not None:
        root = Path(search_root)
    else:
        root = Path(__file__).resolve().parent.parent / "build" / "video-stage1"
    if not root.is_dir():
        return None, None

    def _newest(pattern: str) -> Path | None:
        best_path = None
        best_mtime = -1.0
        try:
            for candidate in root.glob(pattern):
                if not candidate.is_file():
                    continue
                try:
                    mtime = candidate.stat().st_mtime
                except OSError:
                    continue
                if mtime >= best_mtime:
                    best_mtime = mtime
                    best_path = candidate
        except OSError:
            return None
        return best_path

    return _newest("full-*.stdout.log"), _newest("full-*.stderr.log")


def compress_log_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    compressed = zlib.compress(raw, level=6)
    return base64.b64encode(compressed).decode("ascii")


def decompress_log_bytes(encoded) -> bytes:
    if not isinstance(encoded, str) or not encoded:
        return b""
    try:
        compressed = base64.b64decode(encoded.encode("ascii"), validate=True)
        decompressor = zlib.decompressobj()
        out = decompressor.decompress(compressed, MAX_DECOMPRESSED_BYTES + 1)
        if len(out) > MAX_DECOMPRESSED_BYTES:
            return out[:MAX_DECOMPRESSED_BYTES] + b"\n...[truncated decompressed cap]...\n"
        return out
    except Exception:
        return b""


def _sanitize_segment(value: str, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip("-._")
    return cleaned[:48] or fallback


def build_debug_log_message(
    *,
    exchange_id: str,
    reply_requested: bool,
    role: str,
    machine_id: str,
    reason: str,
    start_offset: int = 0,
    log_root=None,
    launcher_log_dir=None,
    hostname: str | None = None,
) -> dict:
    flush_logging_handlers()
    conduit_path = default_conduit_log_path(log_root)
    stdout_path, stderr_path = find_latest_launcher_logs(launcher_log_dir)

    conduit_bytes = read_session_log_bytes(
        conduit_path,
        start_offset=start_offset,
        preamble_bytes=DEFAULT_PREAMBLE_BYTES,
        max_bytes=MAX_CONDUIT_LOG_BYTES,
    )
    stdout_bytes = read_session_log_bytes(
        stdout_path,
        start_offset=0,
        preamble_bytes=0,
        max_bytes=MAX_LAUNCHER_LOG_BYTES,
    )
    stderr_bytes = read_session_log_bytes(
        stderr_path,
        start_offset=0,
        preamble_bytes=0,
        max_bytes=MAX_LAUNCHER_LOG_BYTES,
    )
    return {
        "type": "debug_log_exchange",
        "exchange_id": str(exchange_id),
        "reply_requested": bool(reply_requested),
        "role": str(role or ""),
        "hostname": hostname or socket.gethostname(),
        "machine_id": str(machine_id or ""),
        "reason": str(reason or ""),
        "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "conduit_log_z": compress_log_bytes(conduit_bytes),
        "stdout_log_z": compress_log_bytes(stdout_bytes),
        "stderr_log_z": compress_log_bytes(stderr_bytes),
        "stdout_name": stdout_path.name if stdout_path else "",
        "stderr_name": stderr_path.name if stderr_path else "",
    }


def save_debug_log_bundle(
    peer_data: dict,
    *,
    local_role: str,
    local_machine_id: str,
    local_start_offset: int = 0,
    log_root=None,
    launcher_log_dir=None,
    local_hostname: str | None = None,
) -> Path:
    flush_logging_handlers()
    peer_logs_dir = default_peer_logs_dir(log_root)
    peer_logs_dir.mkdir(parents=True, exist_ok=True)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    peer_role = _sanitize_segment(peer_data.get("role", "peer"), "peer")
    peer_host = _sanitize_segment(peer_data.get("hostname", "unknown"), "unknown")
    exchange_id = str(peer_data.get("exchange_id") or "")
    short_id = _sanitize_segment(exchange_id[:8], uuid.uuid4().hex[:8])

    bundle_dir = peer_logs_dir / f"{stamp}_peer-{peer_role}-{peer_host}_{short_id}"
    suffix = 1
    while bundle_dir.exists():
        suffix += 1
        bundle_dir = peer_logs_dir / f"{stamp}_peer-{peer_role}-{peer_host}_{short_id}_{suffix}"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    peer_conduit = decompress_log_bytes(peer_data.get("conduit_log_z"))
    peer_stdout = decompress_log_bytes(peer_data.get("stdout_log_z"))
    peer_stderr = decompress_log_bytes(peer_data.get("stderr_log_z"))

    local_conduit_path = default_conduit_log_path(log_root)
    local_stdout_path, local_stderr_path = find_latest_launcher_logs(launcher_log_dir)
    local_conduit = read_session_log_bytes(
        local_conduit_path,
        start_offset=local_start_offset,
        preamble_bytes=DEFAULT_PREAMBLE_BYTES,
        max_bytes=MAX_CONDUIT_LOG_BYTES,
    )
    local_stdout = read_session_log_bytes(
        local_stdout_path,
        start_offset=0,
        preamble_bytes=0,
        max_bytes=MAX_LAUNCHER_LOG_BYTES,
    )
    local_stderr = read_session_log_bytes(
        local_stderr_path,
        start_offset=0,
        preamble_bytes=0,
        max_bytes=MAX_LAUNCHER_LOG_BYTES,
    )

    (bundle_dir / "peer_conduit.log").write_bytes(peer_conduit)
    (bundle_dir / "peer_stdout.log").write_bytes(peer_stdout)
    (bundle_dir / "peer_stderr.log").write_bytes(peer_stderr)
    (bundle_dir / "local_conduit.log").write_bytes(local_conduit)
    (bundle_dir / "local_stdout.log").write_bytes(local_stdout)
    (bundle_dir / "local_stderr.log").write_bytes(local_stderr)

    meta = {
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "exchange_id": exchange_id,
        "reason": str(peer_data.get("reason") or ""),
        "reply_requested": bool(peer_data.get("reply_requested")),
        "peer": {
            "role": str(peer_data.get("role") or ""),
            "hostname": str(peer_data.get("hostname") or ""),
            "machine_id": str(peer_data.get("machine_id") or ""),
            "sent_at": str(peer_data.get("sent_at") or ""),
            "stdout_name": str(peer_data.get("stdout_name") or ""),
            "stderr_name": str(peer_data.get("stderr_name") or ""),
            "conduit_bytes": len(peer_conduit),
            "stdout_bytes": len(peer_stdout),
            "stderr_bytes": len(peer_stderr),
        },
        "local": {
            "role": str(local_role or ""),
            "hostname": local_hostname or socket.gethostname(),
            "machine_id": str(local_machine_id or ""),
            "stdout_name": local_stdout_path.name if local_stdout_path else "",
            "stderr_name": local_stderr_path.name if local_stderr_path else "",
            "conduit_bytes": len(local_conduit),
            "stdout_bytes": len(local_stdout),
            "stderr_bytes": len(local_stderr),
            "start_offset": int(local_start_offset),
        },
    }
    (bundle_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    logger.info(
        "[diag][log-exchange] Saved peer logs to %s "
        "(peer_conduit=%dB peer_stdout=%dB peer_stderr=%dB local_conduit=%dB)",
        bundle_dir,
        len(peer_conduit),
        len(peer_stdout),
        len(peer_stderr),
        len(local_conduit),
    )
    return bundle_dir


class DebugLogExchangeManager:
    def __init__(
        self,
        *,
        role: str,
        machine_id: str,
        log_root=None,
        launcher_log_dir=None,
        hostname: str | None = None,
    ):
        self.role = str(role or "")
        self.machine_id = str(machine_id or "")
        self.log_root = log_root
        self.launcher_log_dir = launcher_log_dir
        self.hostname = hostname
        self._lock = threading.Lock()
        self._session_start_offset = 0
        self._pending_events: dict[str, threading.Event] = {}
        self._saved_paths: dict[str, Path] = {}

    def mark_session_start(self) -> int:
        offset = current_log_offset(default_conduit_log_path(self.log_root))
        with self._lock:
            self._session_start_offset = offset
        return offset

    @property
    def session_start_offset(self) -> int:
        with self._lock:
            return self._session_start_offset

    @staticmethod
    def is_live_transport(network) -> bool:
        if network is None:
            return False
        if getattr(network, "_debug_log_exchange_allow_wait", False) is True:
            return True
        try:
            from app.network import NetworkClient, NetworkServer
        except Exception:
            return False
        return isinstance(network, (NetworkServer, NetworkClient))

    def handle_incoming(self, data, *, send_reply=None) -> Path | None:
        if not isinstance(data, dict):
            return None
        exchange_id = str(data.get("exchange_id") or "")
        saved_path = save_debug_log_bundle(
            data,
            local_role=self.role,
            local_machine_id=self.machine_id,
            local_start_offset=self.session_start_offset,
            log_root=self.log_root,
            launcher_log_dir=self.launcher_log_dir,
            local_hostname=self.hostname,
        )
        if data.get("reply_requested") and callable(send_reply):
            reply = build_debug_log_message(
                exchange_id=exchange_id,
                reply_requested=False,
                role=self.role,
                machine_id=self.machine_id,
                reason=f"reply:{data.get('reason', '')}",
                start_offset=self.session_start_offset,
                log_root=self.log_root,
                launcher_log_dir=self.launcher_log_dir,
                hostname=self.hostname,
            )
            try:
                send_reply(reply)
            except Exception as error:
                logger.warning(
                    "[diag][log-exchange] Failed sending reply exchange_id=%s (%s)",
                    exchange_id[:8],
                    type(error).__name__,
                )

        if exchange_id:
            with self._lock:
                self._saved_paths[exchange_id] = saved_path
                event = self._pending_events.get(exchange_id)
            if event is not None:
                event.set()
        return saved_path

    def initiate_exchange(
        self,
        *,
        targets,
        reason: str,
        timeout: float = 2.5,
    ) -> list[Path]:
        started = time.monotonic()
        wait_items: list[tuple[str, threading.Event]] = []
        requested = 0
        start_offset = self.session_start_offset

        try:
            for label, send_fn, can_wait in targets or ():
                if not callable(send_fn):
                    continue
                exchange_id = uuid.uuid4().hex
                event = threading.Event()
                with self._lock:
                    self._pending_events[exchange_id] = event
                payload = build_debug_log_message(
                    exchange_id=exchange_id,
                    reply_requested=True,
                    role=self.role,
                    machine_id=self.machine_id,
                    reason=reason,
                    start_offset=start_offset,
                    log_root=self.log_root,
                    launcher_log_dir=self.launcher_log_dir,
                    hostname=self.hostname,
                )
                try:
                    sent = bool(send_fn(payload))
                except Exception as error:
                    logger.warning(
                        "[diag][log-exchange] Send failed target=%s exchange_id=%s (%s)",
                        label,
                        exchange_id[:8],
                        type(error).__name__,
                    )
                    sent = False
                if sent:
                    requested += 1
                    if can_wait:
                        wait_items.append((exchange_id, event))
                    else:
                        with self._lock:
                            self._pending_events.pop(exchange_id, None)
                else:
                    with self._lock:
                        self._pending_events.pop(exchange_id, None)

            deadline = started + max(0.0, float(timeout))
            for _exchange_id, event in wait_items:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                event.wait(remaining)

            saved: list[Path] = []
            for exchange_id, _event in wait_items:
                with self._lock:
                    path = self._saved_paths.pop(exchange_id, None)
                if path is not None:
                    saved.append(path)

            logger.info(
                "[diag][log-exchange] Completed exchange reason=%s requested=%d received=%d elapsed=%.3fs",
                reason,
                requested,
                len(saved),
                time.monotonic() - started,
            )
            return saved
        finally:
            with self._lock:
                for exchange_id, _event in wait_items:
                    self._pending_events.pop(exchange_id, None)
                    self._saved_paths.pop(exchange_id, None)


def win32_cursor_pos():
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        point = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
            return (int(point.x), int(point.y))
    except Exception:
        pass
    return None


def win32_cursor_info():
    if sys.platform != "win32":
        return None
    try:
        import win32gui

        flags, handle, pos = win32gui.GetCursorInfo()
        return (int(flags), int(handle), (int(pos[0]), int(pos[1])))
    except Exception:
        return None


def win32_window_rect(hwnd):
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        import win32gui

        return tuple(int(v) for v in win32gui.GetWindowRect(hwnd))
    except Exception:
        return None


def win32_dpi_context() -> dict:
    info = {
        "platform": sys.platform,
        "hostname": socket.gethostname(),
        "process_dpi_awareness": None,
        "system_dpi": None,
    }
    if sys.platform != "win32":
        return info
    try:
        import ctypes

        awareness = ctypes.c_int()
        res = ctypes.windll.shcore.GetProcessDpiAwareness(0, ctypes.byref(awareness))
        if res == 0:
            info["process_dpi_awareness"] = int(awareness.value)
    except Exception:
        pass
    try:
        import ctypes

        info["system_dpi"] = int(ctypes.windll.user32.GetDpiForSystem())
    except Exception:
        pass
    return info
