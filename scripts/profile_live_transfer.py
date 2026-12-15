#!/usr/bin/env python3
"""Non-invasive live runtime profiler for Conduit file transfers.

Wraps Conduit's file-transfer classes in memory (without modifying app/) to record
per-second and per-job stage telemetry while running real two-PC transfers:
  - Exact Windows Explorer IStream.Read(count) request sizes & latencies
  - StagedFile.read_available() disk/decrypt/lock latency
  - VirtualPastePublisher COM STA loop & ExplorerPasteSession.observe() overhead
  - TransferSender window-wait %, compression CPU/ratio, per-file ACK drain, ACK RTT
  - TransferReceiver accept_chunk & StagedFile.finalize() (os.fsync) latency
  - Instantaneous 1s throughput vs Conduit's cumulative average
  - FileLaneClient socket audit (TCP_NODELAY, SO_SNDBUF, SO_RCVBUF)

Usage:
  Launch Conduit with live profiling enabled:
    venv\\Scripts\\python.exe scripts\\profile_live_transfer.py --mode live-run

  Verify all instrumentation hooks locally (no GUI):
    venv\\Scripts\\python.exe scripts\\profile_live_transfer.py --mode self-test
"""

from __future__ import annotations

import argparse
from collections import Counter
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


KiB = 1024
MiB = 1024 * 1024


def _default_output_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local_app_data) / "Conduit" / "transfer_profile.jsonl"


def _query_os_timer_ms() -> float | None:
    if os.name != "nt":
        return None
    try:
        ntdll = ctypes.windll.ntdll
        minimum = wintypes.ULONG()
        maximum = wintypes.ULONG()
        current = wintypes.ULONG()
        if ntdll.NtQueryTimerResolution(
            ctypes.byref(minimum), ctypes.byref(maximum), ctypes.byref(current)
        ) == 0:
            return round(current.value / 10_000.0, 3)
    except Exception:
        pass
    return None


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def _stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0, "sum_ms": 0.0}
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50_ms": round(_percentile(ordered, 50), 2),
        "p95_ms": round(_percentile(ordered, 95), 2),
        "max_ms": round(ordered[-1], 2),
        "sum_ms": round(sum(ordered), 1),
    }


class LiveTransferProfiler:
    """Thread-safe collector and 1s rolling reporter for live file transfers."""

    def __init__(self, output_path: Path, report_interval_s: float = 1.0):
        self.output_path = Path(output_path)
        self.report_interval_s = max(0.25, float(report_interval_s))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._reporter_thread: threading.Thread | None = None
        self._sent_at: dict[tuple[str, str, int], float] = {}
        self._active_jobs: dict[str, dict] = {}
        self._window = self._empty_window()
        self._last_report = time.perf_counter()

    @staticmethod
    def _empty_window() -> dict:
        return {
            "tx_raw_bytes": 0,
            "tx_wire_bytes": 0,
            "tx_chunks": 0,
            "tx_encode_ms": [],
            "tx_window_wait_ms": [],
            "tx_file_drain_ms": [],
            "tx_ack_rtt_ms": [],
            "rx_raw_bytes": 0,
            "rx_chunks": 0,
            "rx_accept_ms": [],
            "rx_finalize_ms": [],
            "explorer_read_bytes": 0,
            "explorer_read_calls": 0,
            "explorer_req_sizes": Counter(),
            "explorer_read_total_ms": [],
            "staged_read_ms": [],
            "staged_write_ms": [],
            "observe_calls": 0,
            "observe_ms": [],
        }

    def start(self) -> None:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self._last_report = time.perf_counter()
        self._stop.clear()
        self._reporter_thread = threading.Thread(
            target=self._report_loop, name="transfer-live-profiler", daemon=True
        )
        self._reporter_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._reporter_thread is not None:
            self._reporter_thread.join(timeout=2.0)
        self.flush_window(force=False)

    def emit_event(self, event: str, payload: dict) -> None:
        record = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "os_timer_ms": _query_os_timer_ms(),
            **payload,
        }
        line = json.dumps(record, sort_keys=False)
        try:
            with self.output_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def _report_loop(self) -> None:
        while not self._stop.wait(self.report_interval_s):
            self.flush_window(force=False)

    def flush_window(self, *, force: bool = False) -> dict | None:
        now = time.perf_counter()
        with self._lock:
            dt = max(1e-6, now - self._last_report)
            win = self._window
            has_activity = bool(
                win["tx_chunks"]
                or win["rx_chunks"]
                or win["explorer_read_calls"]
                or win["rx_finalize_ms"]
            )
            if not has_activity and not force:
                self._last_report = now
                return None
            self._window = self._empty_window()
            self._last_report = now

        tx_mib_s = (win["tx_raw_bytes"] / MiB) / dt
        rx_mib_s = (win["rx_raw_bytes"] / MiB) / dt
        exp_mib_s = (win["explorer_read_bytes"] / MiB) / dt
        top_req = win["explorer_req_sizes"].most_common(3)

        tx_wait_pct = min(100.0, (sum(win["tx_window_wait_ms"]) / (dt * 1000.0)) * 100.0)
        tx_drain_pct = min(100.0, (sum(win["tx_file_drain_ms"]) / (dt * 1000.0)) * 100.0)
        obs_ms_sum = sum(win["observe_ms"])
        fin_ms_sum = sum(win["rx_finalize_ms"])
        staged_read_sum = sum(win["staged_read_ms"])

        dominant = "NONE"
        if win["tx_chunks"] > 0:
            if tx_drain_pct >= 30.0:
                dominant = "PER_FILE_ACK_DRAIN"
            elif tx_wait_pct >= 35.0:
                dominant = "SENDER_WINDOW_OR_ACK_RTT"
            elif sum(win["tx_encode_ms"]) >= dt * 400.0:
                dominant = "COMPRESSION_CPU"
        if win["explorer_read_calls"] > 0:
            if staged_read_sum >= dt * 350.0:
                dominant = "STAGED_FILE_READ_DECRYPT_LOCK"
            elif obs_ms_sum >= dt * 150.0:
                dominant = "COM_STA_ENUM_WINDOWS"
            elif exp_mib_s > 0 and exp_mib_s < 5.0 and win["rx_raw_bytes"] >= win["explorer_read_bytes"]:
                dominant = "COM_STA_SLEEP_OR_SMALL_EXPLORER_READ"
        if fin_ms_sum >= dt * 350.0:
            dominant = "STAGED_FINALIZE_FSYNC"

        summary = {
            "window_s": round(dt, 3),
            "dominant_bottleneck": dominant,
            "tx_mib_s": round(tx_mib_s, 3),
            "tx_chunks": win["tx_chunks"],
            "tx_wire_ratio": round(win["tx_wire_bytes"] / win["tx_raw_bytes"], 3)
            if win["tx_raw_bytes"] > 0
            else None,
            "tx_window_wait_pct": round(tx_wait_pct, 1),
            "tx_file_drain_pct": round(tx_drain_pct, 1),
            "tx_encode_ms": _stats(win["tx_encode_ms"]),
            "tx_ack_rtt_ms": _stats(win["tx_ack_rtt_ms"]),
            "rx_mib_s": round(rx_mib_s, 3),
            "rx_chunks": win["rx_chunks"],
            "rx_accept_ms": _stats(win["rx_accept_ms"]),
            "rx_finalize_ms": _stats(win["rx_finalize_ms"]),
            "explorer_mib_s": round(exp_mib_s, 3),
            "explorer_read_calls": win["explorer_read_calls"],
            "explorer_req_sizes": {str(k): v for k, v in top_req},
            "explorer_read_total_ms": _stats(win["explorer_read_total_ms"]),
            "staged_read_ms": _stats(win["staged_read_ms"]),
            "staged_write_ms": _stats(win["staged_write_ms"]),
            "observe_calls": win["observe_calls"],
            "observe_ms": _stats(win["observe_ms"]),
        }
        self.emit_event("window_sample", summary)

        req_desc = ", ".join(f"{sz}B x{cnt}" for sz, cnt in top_req) or "-"
        print(
            f"[PROFILE] timer={_query_os_timer_ms()}ms | "
            f"TX={tx_mib_s:6.2f} MiB/s (wait={tx_wait_pct:4.1f}% drain={tx_drain_pct:4.1f}% ack_p50={summary['tx_ack_rtt_ms']['p50_ms']:4.1f}ms) | "
            f"RX={rx_mib_s:6.2f} MiB/s (fin_sum={fin_ms_sum:5.0f}ms) | "
            f"EXPLORER={exp_mib_s:6.2f} MiB/s (reads={win['explorer_read_calls']} req=[{req_desc}] staged_rd_p50={summary['staged_read_ms']['p50_ms']:4.1f}ms obs={win['observe_calls']}) | "
            f"BOTTLENECK={dominant}",
            flush=True,
        )
        return summary

    def install_hooks(self) -> None:
        from app.file_transfer import compression, explorer_session, receiver, sender, staging, transport
        from app import windows_virtual_files

        prof = self

        # 1. FileLaneClient socket audit
        orig_connect = transport.FileLaneClient.connect

        def hooked_connect(lane_self, host, port, expected_fingerprint, token, session_id=None, timeout=3):
            res = orig_connect(lane_self, host, port, expected_fingerprint, token, session_id=session_id, timeout=timeout)
            sock = lane_self.sock
            if sock is not None:
                try:
                    nodelay = bool(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
                    sndbuf = int(sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF))
                    rcvbuf = int(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))
                    prof.emit_event(
                        "file_lane_client_connected",
                        {"host": host, "port": port, "tcp_nodelay": nodelay, "so_sndbuf": sndbuf, "so_rcvbuf": rcvbuf},
                    )
                    print(
                        f"[PROFILE] FileLaneClient connected {host}:{port} | "
                        f"TCP_NODELAY={nodelay} SO_SNDBUF={sndbuf} SO_RCVBUF={rcvbuf}",
                        flush=True,
                    )
                except OSError:
                    pass
            return res

        transport.FileLaneClient.connect = hooked_connect

        # 2. TransferSender hooks
        orig_encode = sender.encode_chunk
        orig_reserve = sender.TransferSender._reserve_chunk_window
        orig_send_chunk = sender.TransferSender._send_chunk
        orig_wait_acks = sender.TransferSender._wait_for_chunk_acks
        orig_on_ack = sender.TransferSender._on_chunk_received

        def hooked_encode(data, compress):
            t0 = time.perf_counter()
            enc = orig_encode(data, compress)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["tx_encode_ms"].append(dt_ms)
                prof._window["tx_wire_bytes"] += len(enc.data)
            return enc

        def hooked_reserve(snd_self, ack_key, size):
            t0 = time.perf_counter()
            res = orig_reserve(snd_self, ack_key, size)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if dt_ms >= 0.2:
                with prof._lock:
                    prof._window["tx_window_wait_ms"].append(dt_ms)
            return res

        def hooked_send_chunk(snd_self, job_id, relative_path, offset, chunk, compress, **kwargs):
            ack_key = (job_id, relative_path, offset)
            with prof._lock:
                prof._sent_at[ack_key] = time.perf_counter()
            res = orig_send_chunk(snd_self, job_id, relative_path, offset, chunk, compress, **kwargs)
            with prof._lock:
                prof._window["tx_raw_bytes"] += len(chunk)
                prof._window["tx_chunks"] += 1
            return res

        def hooked_wait_acks(snd_self, job_id, relative_path=None):
            t0 = time.perf_counter()
            res = orig_wait_acks(snd_self, job_id, relative_path)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["tx_file_drain_ms"].append(dt_ms)
            return res

        def hooked_on_ack(snd_self, metadata, payload):
            ack_key = (metadata.get("job_id"), metadata.get("relative_path"), metadata.get("offset"))
            with prof._lock:
                started = prof._sent_at.pop(ack_key, None)
                if started is not None:
                    prof._window["tx_ack_rtt_ms"].append((time.perf_counter() - started) * 1000.0)
            return orig_on_ack(snd_self, metadata, payload)

        sender.encode_chunk = hooked_encode
        sender.TransferSender._reserve_chunk_window = hooked_reserve
        sender.TransferSender._send_chunk = hooked_send_chunk
        sender.TransferSender._wait_for_chunk_acks = hooked_wait_acks
        sender.TransferSender._on_chunk_received = hooked_on_ack

        # 3. TransferReceiver hooks
        orig_accept_chunk = receiver.TransferReceiver.accept_chunk
        orig_complete_file = receiver.TransferReceiver.complete_file

        def hooked_accept_chunk(rx_self, metadata, payload):
            t0 = time.perf_counter()
            ok = orig_accept_chunk(rx_self, metadata, payload)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if ok:
                with prof._lock:
                    prof._window["rx_chunks"] += 1
                    prof._window["rx_raw_bytes"] += int(metadata.get("original_size", 0))
                    prof._window["rx_accept_ms"].append(dt_ms)
            return ok

        def hooked_complete_file(rx_self, job_id, relative_path):
            t0 = time.perf_counter()
            res = orig_complete_file(rx_self, job_id, relative_path)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["rx_finalize_ms"].append(dt_ms)
            return res

        receiver.TransferReceiver.accept_chunk = hooked_accept_chunk
        receiver.TransferReceiver.complete_file = hooked_complete_file

        # 4. StagedFile hooks
        orig_staged_write = staging.StagedFile.write
        orig_staged_read = staging.StagedFile.read_available

        def hooked_staged_write(sf_self, offset, data):
            t0 = time.perf_counter()
            res = orig_staged_write(sf_self, offset, data)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["staged_write_ms"].append(dt_ms)
            return res

        def hooked_staged_read(sf_self, offset, count):
            t0 = time.perf_counter()
            data = orig_staged_read(sf_self, offset, count)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["staged_read_ms"].append(dt_ms)
            return data

        staging.StagedFile.write = hooked_staged_write
        staging.StagedFile.read_available = hooked_staged_read

        # 5. Explorer CallbackStream.Read hook (records EXACT read sizes from Windows Explorer!)
        orig_cb_read = windows_virtual_files.CallbackStream.Read

        def hooked_cb_read(cb_self, count):
            t0 = time.perf_counter()
            data = orig_cb_read(cb_self, count)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["explorer_read_calls"] += 1
                prof._window["explorer_read_bytes"] += len(data)
                prof._window["explorer_req_sizes"][int(count)] += 1
                prof._window["explorer_read_total_ms"].append(dt_ms)
            return data

        windows_virtual_files.CallbackStream.Read = hooked_cb_read

        # 6. ExplorerPasteSession.observe hook
        orig_observe = explorer_session.ExplorerPasteSession.observe

        def hooked_observe(sess_self):
            t0 = time.perf_counter()
            res = orig_observe(sess_self)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            with prof._lock:
                prof._window["observe_calls"] += 1
                prof._window["observe_ms"].append(dt_ms)
            return res

        explorer_session.ExplorerPasteSession.observe = hooked_observe


def run_self_test(output_path: Path) -> int:
    from app.crypto import IdentityStore
    from app.file_transfer.compression import MAX_CHUNK_SIZE
    from app.file_transfer.hashing import new_hasher
    from app.file_transfer.models import FileItem, ItemType, Manifest
    from app.file_transfer.receiver import TransferReceiver
    from app.file_transfer.sender import TransferSender
    from app.file_transfer.transport import FileLaneClient, FileLaneServer
    from app.windows_virtual_files import CallbackStream

    profiler = LiveTransferProfiler(output_path, report_interval_s=0.5)
    profiler.install_hooks()
    profiler.start()

    tmp = Path(tempfile.mkdtemp(prefix="conduit_live_prof_selftest_"))
    server = None
    client = None
    try:
        identity = IdentityStore(tmp / "id", legacy_root=False).load_or_create()
        server = FileLaneServer(host="127.0.0.1", port=0, identity=identity)
        receiver = TransferReceiver(tmp / "staging", stream_close_grace=0.05)
        receiver.attach(server)
        if not server.start():
            raise RuntimeError("FileLaneServer failed to start")

        token = secrets.token_urlsafe(24)
        sid = f"self-{secrets.token_hex(4)}"
        server.offer_session(token, session_id=sid)

        client = FileLaneClient(peer_identity="self-test-client")
        client.connect("127.0.0.1", server.port, identity.fingerprint, token, session_id=sid, timeout=5)
        sender = TransferSender(client)

        chunk = os.urandom(MAX_CHUNK_SIZE)
        n_chunks = 16  # 4 MiB
        h = new_hasher("blake3")
        for _ in range(n_chunks):
            h.update(chunk)
        digest = h.hexdigest()
        total_size = n_chunks * MAX_CHUNK_SIZE

        class _MemSrc:
            size = total_size
            hash_algorithm = "blake3"
            def __init__(self, d):
                self.digest = d
            def iter_chunks(self):
                for _ in range(n_chunks):
                    yield chunk

        item = FileItem("sample.bin", ItemType.FILE, total_size, 1, digest)
        manifest = Manifest.create([item], hash_algorithm="blake3")
        sender.send_job(manifest, {"sample.bin": _MemSrc(digest)}, announce_manifest=True)

        # Simulate Explorer reading in 64 KiB chunks via CallbackStream
        stream = CallbackStream(
            lambda off, cnt: receiver.read_range(manifest.job_id, "sample.bin", off, cnt),
            total_size,
            on_read=lambda off, cnt: receiver.record_stream_read(manifest.job_id, "sample.bin", off, cnt),
        )
        read_total = 0
        while True:
            buf = stream.Read(64 * KiB)
            if not buf:
                break
            read_total += len(buf)
        assert read_total == total_size, f"Expected {total_size}, got {read_total}"
        receiver.cancel_job(manifest.job_id, "SelfTestCleanup")
        sample = profiler.flush_window(force=True)
        print(f"\nSelf-test passed! Telemetry written to {output_path}")
        if sample:
            print(
                f"Verified hooks: tx_chunks={sample['tx_chunks']}, rx_chunks={sample['rx_chunks']}, "
                f"explorer_reads={sample['explorer_read_calls']}, req_sizes={sample['explorer_req_sizes']}"
            )
        return 0
    finally:
        profiler.stop()
        if client is not None:
            client.close()
        if server is not None:
            server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def run_live_conduit(output_path: Path, interval_s: float) -> int:
    profiler = LiveTransferProfiler(output_path, report_interval_s=interval_s)
    profiler.install_hooks()
    profiler.start()
    print(f"[PROFILE] Live instrumentation active -> {output_path}", flush=True)
    print("[PROFILE] Launching Conduit GUI. Copy/paste files normally to capture per-second telemetry.\n", flush=True)
    try:
        import run as conduit_entry
        conduit_entry.main([])
        return 0
    finally:
        profiler.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live non-invasive profiler for Conduit file transfers."
    )
    parser.add_argument(
        "--mode",
        choices=("live-run", "self-test"),
        default="live-run",
        help="live-run launches Conduit with profiling hooks; self-test verifies hooks locally.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=_default_output_path(),
        help="JSONL output path (default: %%LOCALAPPDATA%%\\Conduit\\transfer_profile.jsonl)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Reporting interval in seconds (default: 1.0)",
    )
    args = parser.parse_args(argv)
    if args.mode == "self-test":
        return run_self_test(args.out)
    return run_live_conduit(args.out, args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
