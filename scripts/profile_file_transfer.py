#!/usr/bin/env python3
"""Profile every stage of Conduit's file-transfer pipeline without editing app/."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import queue
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import json


REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pythoncom
import win32api
import win32event

from app.crypto import IdentityStore
from app.file_transfer.compression import (
    MAX_CHUNK_SIZE,
    decode_chunk,
    encode_chunk,
    should_compress,
)
from app.file_transfer.explorer_session import WindowsExplorerAdapter
from app.file_transfer.models import FileItem, ItemType, Manifest
from app.file_transfer.receiver import TransferReceiver
from app.file_transfer.sender import TransferSender
from app.file_transfer.source import SourceFile
from app.file_transfer.staging import StagedFile
from app.file_transfer.transport import FileLaneClient, FileLaneServer
from app.file_transfer.hashing import new_hasher
from app.windows_virtual_files import open_callback_stream


KiB = 1024
MiB = 1024 * 1024


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def summarize_ms(samples: list[float]) -> dict:
    if not samples:
        return {"n": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0, "total_ms": 0.0}
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "p50_ms": round(_percentile(ordered, 50), 3),
        "p95_ms": round(_percentile(ordered, 95), 3),
        "p99_ms": round(_percentile(ordered, 99), 3),
        "max_ms": round(ordered[-1], 3),
        "total_ms": round(sum(ordered), 2),
    }


def _default_appdata_staging_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local_app_data) / "Conduit" / "transfers" / "_profile_tmp"


def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 80))
            ip = probe.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def probe_windows_timer() -> dict:
    info: dict[str, object] = {}
    try:
        ntdll = ctypes.windll.ntdll
        minimum = wintypes.ULONG()
        maximum = wintypes.ULONG()
        current = wintypes.ULONG()
        status = ntdll.NtQueryTimerResolution(
            ctypes.byref(minimum), ctypes.byref(maximum), ctypes.byref(current)
        )
        if status == 0:
            info["nt_min_ms"] = round(minimum.value / 10_000.0, 4)
            info["nt_max_ms"] = round(maximum.value / 10_000.0, 4)
            info["nt_current_ms"] = round(current.value / 10_000.0, 4)
    except Exception as exc:
        info["nt_query_error"] = type(exc).__name__

    samples = []
    for _ in range(40):
        t0 = time.perf_counter()
        time.sleep(0.005)
        samples.append((time.perf_counter() - t0) * 1000.0)
    info["sleep_5ms_stats"] = summarize_ms(samples)
    return info


def stage1_manifest_hashing(work_dir: Path, size_mb: int) -> dict:
    target = work_dir / f"stage1_incompressible_{size_mb}mib.bin"
    total_bytes = size_mb * MiB
    try:
        with target.open("wb") as f:
            remaining = total_bytes
            while remaining > 0:
                block = min(4 * MiB, remaining)
                f.write(os.urandom(block))
                remaining -= block

        results = {}
        for algo in ("blake3", "sha256"):
            t0 = time.perf_counter()
            snap = SourceFile.snapshot(target, chunk_size=MAX_CHUNK_SIZE, hash_algorithm=algo)
            elapsed = time.perf_counter() - t0
            mib_s = (snap.size / MiB) / elapsed if elapsed > 0 else 0.0
            results[algo] = {
                "bytes": snap.size,
                "elapsed_s": round(elapsed, 4),
                "mib_s": round(mib_s, 2),
            }
        return results
    finally:
        target.unlink(missing_ok=True)


def stage2_compression(size_mb: int = 16) -> dict:
    total_bytes = size_mb * MiB
    chunk_count = total_bytes // MAX_CHUNK_SIZE

    compressible = (
        b"2026-12-13 19:32:20 INFO [worker] conduit.file_transfer: chunk payload repeated telemetry record\n"
        * ((MAX_CHUNK_SIZE // 96) + 1)
    )[:MAX_CHUNK_SIZE]

    cases = []

    # 1. Compressible .txt
    chunks_txt = [compressible for _ in range(chunk_count)]
    cases.append(("compressible_txt", "sample.txt", chunks_txt))

    # 2. Incompressible .bin
    chunks_rand = [os.urandom(MAX_CHUNK_SIZE) for _ in range(chunk_count)]
    cases.append(("incompressible_bin", "archive.bin", chunks_rand))

    # 3. Worst-case hybrid .bin: compressible first 256 KiB header, random body
    chunks_hybrid = [b"\x00" * MAX_CHUNK_SIZE] + chunks_rand[1:]
    cases.append(("hybrid_header_compressible_bin", "disk_image.bin", chunks_hybrid))

    out = {}
    for key, filename, chunks in cases:
        compress = should_compress(filename, total_bytes, chunks[0])
        enc_ms = []
        dec_ms = []
        wire_bytes = 0
        encoded_list = []

        t_enc0 = time.perf_counter()
        for c in chunks:
            ts = time.perf_counter()
            enc = encode_chunk(c, compress)
            enc_ms.append((time.perf_counter() - ts) * 1000.0)
            wire_bytes += len(enc.data)
            encoded_list.append(enc)
        enc_elapsed = time.perf_counter() - t_enc0

        t_dec0 = time.perf_counter()
        for enc in encoded_list:
            ts = time.perf_counter()
            _ = decode_chunk(enc.data, enc.compressed, enc.original_size)
            dec_ms.append((time.perf_counter() - ts) * 1000.0)
        dec_elapsed = time.perf_counter() - t_dec0

        out[key] = {
            "filename": filename,
            "raw_bytes": total_bytes,
            "should_compress": compress,
            "wire_bytes": wire_bytes,
            "wire_ratio": round(wire_bytes / total_bytes, 4),
            "encode_mib_s": round((total_bytes / MiB) / enc_elapsed, 2) if enc_elapsed > 0 else 0.0,
            "decode_mib_s": round((total_bytes / MiB) / dec_elapsed, 2) if dec_elapsed > 0 else 0.0,
            "encode_chunk_ms": summarize_ms(enc_ms),
            "decode_chunk_ms": summarize_ms(dec_ms),
        }
    return out


class _CountingCipher:
    def __init__(self, inner):
        self._inner = inner
        self.decrypt_calls = 0
        self.decrypt_output_bytes = 0

    def encrypt(self, nonce, data, aad):
        return self._inner.encrypt(nonce, data, aad)

    def decrypt(self, nonce, ciphertext, aad):
        plain = self._inner.decrypt(nonce, ciphertext, aad)
        self.decrypt_calls += 1
        self.decrypt_output_bytes += len(plain)
        return plain


class _CountingLock:
    def __init__(self, inner):
        self._inner = inner
        self.lock_wait_ms: list[float] = []
        self.record_waits = False

    def __enter__(self):
        if self.record_waits:
            t0 = time.perf_counter()
            self._inner.acquire()
            self.lock_wait_ms.append((time.perf_counter() - t0) * 1000.0)
        else:
            self._inner.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._inner.release()
        return False


def stage3_staging(temp_root: Path, appdata_root: Path, write_mb: int = 16) -> dict:
    # 3A: Pure write + finalize comparison (%TEMP% vs %LOCALAPPDATA%\Conduit\transfers\_profile_tmp)
    chunk_data = os.urandom(MAX_CHUNK_SIZE)
    chunk_count = (write_mb * MiB) // MAX_CHUNK_SIZE
    h = new_hasher("blake3")
    for _ in range(chunk_count):
        h.update(chunk_data)
    digest = h.hexdigest()
    expected_size = chunk_count * MAX_CHUNK_SIZE

    pure_write = {}
    for label, root in (("temp_dir", temp_root), ("appdata_transfers", appdata_root)):
        root.mkdir(parents=True, exist_ok=True)
        staged = StagedFile(
            root,
            f"profwrite_{secrets.token_hex(6)}",
            "payload.bin",
            expected_size,
            digest,
            encryption_key=AESGCM.generate_key(bit_length=256),
            hash_algorithm="blake3",
        )
        write_samples = []
        finalized = False
        try:
            t0 = time.perf_counter()
            for idx in range(chunk_count):
                ts = time.perf_counter()
                staged.write(idx * MAX_CHUNK_SIZE, chunk_data)
                write_samples.append((time.perf_counter() - ts) * 1000.0)
            write_elapsed = time.perf_counter() - t0
            tf0 = time.perf_counter()
            staged.finalize()
            finalized = True
            finalize_ms = (time.perf_counter() - tf0) * 1000.0
            pure_write[label] = {
                "bytes": expected_size,
                "write_elapsed_s": round(write_elapsed, 4),
                "write_mib_s": round((expected_size / MiB) / write_elapsed, 2) if write_elapsed > 0 else 0.0,
                "finalize_ms": round(finalize_ms, 2),
                "chunk_write_ms": summarize_ms(write_samples),
            }
        finally:
            if finalized:
                staged.storage_path.unlink(missing_ok=True)
            else:
                staged.abort()

    # 3B: Concurrent writer + reader contention on StagedFile.read_available in AppData staging dir
    # Keep reader open on a live partial StagedFile (matching active streaming) while writer feeds chunks.
    contention = {}
    dummy_digest = hashlib.sha256(b"profile").hexdigest()
    max_cap_bytes = 8 * MiB
    max_cap_seconds = 4.0

    for read_size in (4 * KiB, 16 * KiB, 64 * KiB, 256 * KiB):
        staged = StagedFile(
            appdata_root,
            f"profcont_{read_size}_{secrets.token_hex(4)}",
            "stream.bin",
            256 * MiB,
            dummy_digest,
            encryption_key=AESGCM.generate_key(bit_length=256),
            hash_algorithm="sha256",
        )
        cipher_proxy = _CountingCipher(staged._cipher)
        lock_proxy = _CountingLock(staged._lock)
        staged._cipher = cipher_proxy
        staged._lock = lock_proxy

        stop_writer = threading.Event()
        writer_chunk_ms = []
        writer_bytes = 0

        # Seed first 1 MiB before starting reader
        for idx in range(4):
            staged.write(idx * MAX_CHUNK_SIZE, chunk_data)
            writer_bytes += MAX_CHUNK_SIZE

        def writer_worker(start_idx: int):
            nonlocal writer_bytes
            lock_proxy.record_waits = True
            idx = start_idx
            while not stop_writer.is_set() and writer_bytes + MAX_CHUNK_SIZE <= 128 * MiB:
                ts = time.perf_counter()
                try:
                    staged.write(idx * MAX_CHUNK_SIZE, chunk_data)
                except ValueError:
                    break
                writer_chunk_ms.append((time.perf_counter() - ts) * 1000.0)
                writer_bytes += MAX_CHUNK_SIZE
                idx += 1

        wt = threading.Thread(target=writer_worker, args=(4,), daemon=True)
        wt.start()

        read_ms = []
        bytes_read = 0
        read_calls = 0
        offset = 0
        t_start = time.perf_counter()
        try:
            while bytes_read < max_cap_bytes and (time.perf_counter() - t_start) < max_cap_seconds:
                ts = time.perf_counter()
                out = staged.read_available(offset, read_size)
                dt_ms = (time.perf_counter() - ts) * 1000.0
                if not out:
                    if writer_bytes >= 128 * MiB:
                        break
                    time.sleep(0.001)
                    continue
                read_ms.append(dt_ms)
                read_calls += 1
                bytes_read += len(out)
                offset += len(out)
            elapsed = time.perf_counter() - t_start
        finally:
            stop_writer.set()
            wt.join(timeout=2.0)
            staged.abort()

        amp = (cipher_proxy.decrypt_output_bytes / bytes_read) if bytes_read > 0 else 0.0
        contention[f"read_{read_size // KiB}KiB"] = {
            "read_size_bytes": read_size,
            "bytes_read": bytes_read,
            "elapsed_s": round(elapsed, 4),
            "read_mib_s": round((bytes_read / MiB) / elapsed, 3) if elapsed > 0 else 0.0,
            "open_close_calls": read_calls,
            "decrypt_calls": cipher_proxy.decrypt_calls,
            "decrypted_bytes": cipher_proxy.decrypt_output_bytes,
            "decrypt_amplification": round(amp, 2),
            "read_call_ms": summarize_ms(read_ms),
            "writer_chunks_during_test": len(writer_chunk_ms),
            "writer_chunk_ms": summarize_ms(writer_chunk_ms),
            "lock_acquire_wait_ms": summarize_ms(lock_proxy.lock_wait_ms),
        }

    return {"pure_write": pure_write, "concurrent_read_available": contention}


def _run_com_sta_case(
    mode: str,
    read_size: int,
    *,
    backing_bytes: bytes | None = None,
    staged_file: StagedFile | None = None,
    total_size: int,
    max_cap_bytes: int = 8 * MiB,
    max_cap_seconds: float = 3.0,
) -> dict:
    adapter = WindowsExplorerAdapter()
    ready = threading.Event()
    stop_event = threading.Event()
    mta_done = threading.Event()
    marshal_holder: dict[str, object] = {}
    sta_errors: list[str] = []
    pump_iterations = 0
    enum_calls = 0

    def _read_range(offset: int, count: int) -> bytes:
        if staged_file is not None:
            return staged_file.read_available(offset, count)
        assert backing_bytes is not None
        return backing_bytes[offset : offset + count]

    def sta_thread():
        nonlocal pump_iterations, enum_calls
        pythoncom.OleInitialize()
        stop_handle = None
        wrapped = None
        try:
            stop_handle = win32event.CreateEvent(None, True, False, None)
            marshal_holder["stop_handle"] = stop_handle
            windows = adapter.list_windows() if mode == "current_popup_tracked" else ()
            sample_hwnd = next((w.hwnd for w in windows if w.visible), windows[0].hwnd if windows else 0)

            wrapped = open_callback_stream(_read_range, total_size)
            marshal_stream = pythoncom.CoMarshalInterThreadInterfaceInStream(
                pythoncom.IID_IStream, wrapped
            )
            marshal_holder["stream"] = marshal_stream
            ready.set()

            last_observe = time.perf_counter()
            if mode == "event_driven_msgwait":
                pythoncom.PumpWaitingMessages()
                while not stop_event.is_set():
                    res = win32event.MsgWaitForMultipleObjects(
                        [stop_handle], False, 50, win32event.QS_ALLINPUT
                    )
                    pump_iterations += 1
                    pythoncom.PumpWaitingMessages()
                    now = time.perf_counter()
                    if now - last_observe >= 0.1:
                        if sample_hwnd:
                            adapter.window_snapshot(sample_hwnd)
                        last_observe = now
                    if res == win32event.WAIT_OBJECT_0:
                        break
            else:
                while not stop_event.is_set():
                    pump_iterations += 1
                    pythoncom.PumpWaitingMessages()
                    if mode in ("current_with_enum_windows", "current_enum_windows_plus_staged_file"):
                        adapter.list_windows()
                        enum_calls += 1
                    elif mode == "current_popup_tracked" and sample_hwnd:
                        adapter.window_snapshot(sample_hwnd)
                    if mode == "current_15ms_timer_tick":
                        # Default Windows laptop timer resolution (15.625 ms tick) when no 1ms multimedia timer is active
                        time.sleep(0.0156)
                    else:
                        time.sleep(0.005)
            # Drain final release messages after MTA releases remote_stream
            mta_done.wait(timeout=2.0)
            for _ in range(5):
                pythoncom.PumpWaitingMessages()
                time.sleep(0.001)
        except Exception as exc:
            sta_errors.append(f"{type(exc).__name__}: {exc}")
            ready.set()
        finally:
            wrapped = None
            marshal_holder.pop("stream", None)
            if stop_handle is not None:
                win32api.CloseHandle(stop_handle)
            pythoncom.CoUninitialize()

    st = threading.Thread(target=sta_thread, daemon=True)
    st.start()
    ready.wait(timeout=5.0)
    if sta_errors or "stream" not in marshal_holder:
        stop_event.set()
        st.join(timeout=2.0)
        raise RuntimeError(f"STA initialization failed: {sta_errors}")

    mta_result: dict[str, object] = {}

    def mta_thread():
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        remote_stream = None
        read_latencies = []
        bytes_read = 0
        try:
            marshal_stream = marshal_holder["stream"]
            remote_stream = pythoncom.CoGetInterfaceAndReleaseStream(
                marshal_stream, pythoncom.IID_IStream
            )
            t0 = time.perf_counter()
            while (
                bytes_read < max_cap_bytes
                and bytes_read < total_size
                and (time.perf_counter() - t0) < max_cap_seconds
            ):
                ts = time.perf_counter()
                chunk = remote_stream.Read(read_size)
                dt_ms = (time.perf_counter() - ts) * 1000.0
                if not chunk:
                    break
                read_latencies.append(dt_ms)
                bytes_read += len(chunk)
            elapsed = time.perf_counter() - t0
            mta_result["bytes_read"] = bytes_read
            mta_result["elapsed_s"] = elapsed
            mta_result["read_calls"] = len(read_latencies)
            mta_result["read_ms"] = summarize_ms(read_latencies)
        except Exception as exc:
            mta_result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            remote_stream = None
            mta_done.set()
            pythoncom.CoUninitialize()

    mt = threading.Thread(target=mta_thread, daemon=True)
    mt.start()
    mt.join(timeout=max_cap_seconds + 5.0)
    stop_event.set()
    stop_handle = marshal_holder.get("stop_handle")
    if stop_handle is not None:
        try:
            win32event.SetEvent(stop_handle)
        except Exception:
            pass
    st.join(timeout=3.0)

    if "error" in mta_result:
        raise RuntimeError(str(mta_result["error"]))

    bytes_read = int(mta_result.get("bytes_read", 0))
    elapsed = float(mta_result.get("elapsed_s", 0.0))
    return {
        "mode": mode,
        "read_size_bytes": read_size,
        "bytes_read": bytes_read,
        "elapsed_s": round(elapsed, 4),
        "mib_s": round((bytes_read / MiB) / elapsed, 3) if elapsed > 0 else 0.0,
        "read_calls": mta_result.get("read_calls", 0),
        "pump_iterations": pump_iterations,
        "enum_windows_calls": enum_calls,
        "read_call_ms": mta_result.get("read_ms"),
    }


def stage4_com_sta(appdata_root: Path) -> dict:
    adapter = WindowsExplorerAdapter()
    enum_ms = []
    window_counts = []
    for _ in range(20):
        t0 = time.perf_counter()
        wins = adapter.list_windows()
        enum_ms.append((time.perf_counter() - t0) * 1000.0)
        window_counts.append(len(wins))

    backing_size = 16 * MiB
    backing = b"\x5a" * backing_size

    modes = (
        "current_with_enum_windows",
        "current_popup_tracked",
        "current_sleep_only",
        "current_15ms_timer_tick",
        "event_driven_msgwait",
    )
    read_sizes = (4 * KiB, 16 * KiB, 64 * KiB, 256 * KiB)

    matrix = {}
    for mode in modes:
        mode_results = {}
        for rsize in read_sizes:
            res = _run_com_sta_case(
                mode,
                rsize,
                backing_bytes=backing,
                total_size=backing_size,
                max_cap_bytes=8 * MiB,
                max_cap_seconds=3.0,
            )
            mode_results[f"{rsize // KiB}KiB"] = res
        matrix[mode] = mode_results

    # Also test compound effect: current EnumWindows loop + live partial StagedFile (read_available)
    appdata_root.mkdir(parents=True, exist_ok=True)
    chunk_data = os.urandom(MAX_CHUNK_SIZE)
    staged_mb = 8
    chunks_n = (staged_mb * MiB) // MAX_CHUNK_SIZE
    h = new_hasher("blake3")
    for _ in range(chunks_n):
        h.update(chunk_data)
    staged = StagedFile(
        appdata_root,
        f"profcom_{secrets.token_hex(6)}",
        "compound.bin",
        staged_mb * MiB,
        h.hexdigest(),
        encryption_key=AESGCM.generate_key(bit_length=256),
        hash_algorithm="blake3",
    )
    compound = {}
    try:
        for idx in range(chunks_n):
            staged.write(idx * MAX_CHUNK_SIZE, chunk_data)
        for rsize in (4 * KiB, 64 * KiB):
            compound[f"{rsize // KiB}KiB"] = _run_com_sta_case(
                "current_enum_windows_plus_staged_file",
                rsize,
                staged_file=staged,
                total_size=staged_mb * MiB,
                max_cap_bytes=4 * MiB,
                max_cap_seconds=3.0,
            )
    finally:
        staged.abort()

    return {
        "list_windows_probe": {
            "avg_windows": round(sum(window_counts) / len(window_counts), 1) if window_counts else 0.0,
            "latency_ms": summarize_ms(enum_ms),
        },
        "com_pump_matrix": matrix,
        "compound_enum_plus_staged_file": compound,
    }


class LocalTcpLatencyProxy:
    """Full-duplex local TCP RTT simulator with non-blocking queue per direction."""

    def __init__(self, target_host: str, target_port: int, rtt_ms: float):
        self.target_host = target_host
        self.target_port = target_port
        self.half_rtt_s = max(0.0, rtt_ms / 2000.0)
        self._stop = threading.Event()
        self._listen_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen_sock.bind(("127.0.0.1", 0))
        self._listen_sock.listen(4)
        self._listen_sock.settimeout(0.2)
        self.port = self._listen_sock.getsockname()[1]
        self._sockets: list[socket.socket] = []
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        t = threading.Thread(target=self._accept_loop, daemon=True)
        t.start()
        self._threads.append(t)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client_sock, _ = self._listen_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                upstream_sock = socket.create_connection((self.target_host, self.target_port), timeout=3.0)
                upstream_sock.settimeout(None)
                client_sock.settimeout(None)
                for s in (client_sock, upstream_sock):
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._sockets.extend((client_sock, upstream_sock))
                self._spawn_pipe(client_sock, upstream_sock)
                self._spawn_pipe(upstream_sock, client_sock)
            except OSError:
                try:
                    client_sock.close()
                except OSError:
                    pass

    def _spawn_pipe(self, src: socket.socket, dst: socket.socket) -> None:
        q: queue.Queue[tuple[float, bytes] | None] = queue.Queue()

        def reader():
            try:
                while not self._stop.is_set():
                    data = src.recv(65536)
                    if not data:
                        break
                    q.put((time.perf_counter() + self.half_rtt_s, data))
            except OSError:
                pass
            finally:
                q.put(None)

        def writer():
            try:
                while True:
                    item = q.get()
                    if item is None:
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        break
                    release_at, data = item
                    delay = release_at - time.perf_counter()
                    if delay > 0:
                        time.sleep(delay)
                    dst.sendall(data)
            except OSError:
                pass

        for fn in (reader, writer):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        try:
            self._listen_sock.close()
        except OSError:
            pass
        for s in self._sockets:
            try:
                s.close()
            except OSError:
                pass


class _MemorySource:
    """In-memory chunk source matching SourceFile interface for isolating transport/staging."""

    def __init__(self, chunk_data: bytes, chunk_count: int, digest: str, hash_algorithm: str = "blake3"):
        self._chunk = chunk_data
        self._count = chunk_count
        self.size = len(chunk_data) * chunk_count
        self.digest = digest
        self.hash_algorithm = hash_algorithm

    def iter_chunks(self):
        for _ in range(self._count):
            yield self._chunk


def _instrument_sender_and_receiver(sender: TransferSender, receiver: TransferReceiver):
    stats = {
        "window_wait_s": 0.0,
        "window_wait_events": 0,
        "lane_send_ms": [],
        "ack_rtt_ms": [],
        "accept_chunk_ms": [],
    }
    sent_at: dict[tuple[str, str, int], float] = {}
    stats_lock = threading.Lock()

    orig_reserve = sender._reserve_chunk_window
    orig_send_chunk = sender._send_chunk
    orig_on_ack = sender._on_chunk_received
    orig_accept_chunk = receiver.accept_chunk

    def wrapped_reserve(ack_key, size):
        t0 = time.perf_counter()
        result = orig_reserve(ack_key, size)
        dt = time.perf_counter() - t0
        if dt >= 0.0002:
            with stats_lock:
                stats["window_wait_s"] += dt
                stats["window_wait_events"] += 1
        return result

    def wrapped_send_chunk(job_id, relative_path, offset, chunk, compress, **kwargs):
        ack_key = (job_id, relative_path, offset)
        with stats_lock:
            sent_at[ack_key] = time.perf_counter()
        t0 = time.perf_counter()
        res = orig_send_chunk(job_id, relative_path, offset, chunk, compress, **kwargs)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        with stats_lock:
            stats["lane_send_ms"].append(dt_ms)
        return res

    def wrapped_on_ack(metadata, payload):
        ack_key = (metadata.get("job_id"), metadata.get("relative_path"), metadata.get("offset"))
        t_start = None
        with stats_lock:
            t_start = sent_at.pop(ack_key, None)
        if t_start is not None:
            stats["ack_rtt_ms"].append((time.perf_counter() - t_start) * 1000.0)
        return orig_on_ack(metadata, payload)

    def wrapped_accept_chunk(metadata, payload):
        t0 = time.perf_counter()
        ok = orig_accept_chunk(metadata, payload)
        stats["accept_chunk_ms"].append((time.perf_counter() - t0) * 1000.0)
        return ok

    sender._reserve_chunk_window = wrapped_reserve
    sender._send_chunk = wrapped_send_chunk
    sender._on_chunk_received = wrapped_on_ack
    # Re-bind chunk_received callback if lane already registered bound method
    if hasattr(sender.lane, "_callbacks") and "chunk_received" in sender.lane._callbacks:
        cbs = sender.lane._callbacks["chunk_received"]
        for i, cb in enumerate(cbs):
            if getattr(cb, "__name__", "") == "_on_chunk_received":
                cbs[i] = wrapped_on_ack
    receiver.accept_chunk = wrapped_accept_chunk
    return stats


class _ServerSendLane:
    """Adapter presenting a FileLaneServer session to TransferSender for Server->Client profiling."""

    supports_chunk_ack = True

    def __init__(self, server: FileLaneServer, session_id: str):
        self._server = server
        self._session_id = session_id
        self._callbacks = server._callbacks

    def register_callback(self, event_type, callback):
        self._server.register_callback(event_type, callback)

    def send(self, metadata, payload=b""):
        return self._server.send(metadata, payload, session_id=self._session_id)


def stage5_end_to_end_tls(temp_root: Path, appdata_root: Path, xfer_mb: int = 8) -> dict:
    id_dir = temp_root / "identity_stage5"
    identity = IdentityStore(id_dir, legacy_root=False).load_or_create()

    chunk_data = os.urandom(MAX_CHUNK_SIZE)
    chunk_count = max(1, (xfer_mb * MiB) // MAX_CHUNK_SIZE)
    total_size = chunk_count * MAX_CHUNK_SIZE
    h = new_hasher("blake3")
    for _ in range(chunk_count):
        h.update(chunk_data)
    digest = h.hexdigest()

    # (name, direction, window_bytes, client_nodelay, rtt_ms, with_com_reader)
    scenarios = [
        ("cli2srv_1MiB_nodelay_off_rtt0ms", "cli2srv", 1 * MiB, False, 0.0, False),
        ("cli2srv_1MiB_nodelay_on_rtt0ms", "cli2srv", 1 * MiB, True, 0.0, False),
        ("cli2srv_1MiB_nodelay_off_rtt20ms", "cli2srv", 1 * MiB, False, 20.0, False),
        ("cli2srv_1MiB_nodelay_on_rtt20ms", "cli2srv", 1 * MiB, True, 20.0, False),
        ("cli2srv_4MiB_nodelay_on_rtt20ms", "cli2srv", 4 * MiB, True, 20.0, False),
        ("cli2srv_8MiB_nodelay_on_rtt20ms", "cli2srv", 8 * MiB, True, 20.0, False),
        ("srv2cli_1MiB_nodelay_off_rtt20ms", "srv2cli", 1 * MiB, False, 20.0, False),
        ("srv2cli_4MiB_nodelay_on_rtt20ms", "srv2cli", 4 * MiB, True, 20.0, False),
        ("end_to_end_plus_com_sta_reader_64KiB", "cli2srv", 1 * MiB, False, 0.0, True),
    ]

    results = {}
    for name, direction, window_bytes, client_nodelay, rtt_ms, with_com_reader in scenarios:
        staging_sub = appdata_root / f"stage5_{name}"
        staging_sub.mkdir(parents=True, exist_ok=True)
        server = FileLaneServer(host="127.0.0.1", port=0, identity=identity)
        receiver = TransferReceiver(staging_sub, stream_close_grace=0.05)
        if direction == "cli2srv":
            receiver.attach(server)
        proxy = None
        client = None
        com_thread_err: list[str] = []
        com_result: dict[str, object] = {}

        try:
            if not server.start():
                raise RuntimeError("FileLaneServer failed to start")
            target_port = server.port
            if rtt_ms > 0:
                proxy = LocalTcpLatencyProxy("127.0.0.1", server.port, rtt_ms)
                proxy.start()
                target_port = proxy.port

            token = secrets.token_urlsafe(24)
            session_id = f"prof-{secrets.token_hex(6)}"
            server.offer_session(token, session_id=session_id)

            client = FileLaneClient(peer_identity=f"profile-client-{secrets.token_hex(4)}")
            client.connect("127.0.0.1", target_port, identity.fingerprint, token, session_id=session_id, timeout=5)
            default_client_nodelay = (
                bool(client.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
                if client.sock is not None
                else None
            )
            client_sndbuf = (
                int(client.sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF))
                if client.sock is not None
                else None
            )
            client_rcvbuf = (
                int(client.sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))
                if client.sock is not None
                else None
            )
            if client_nodelay and client.sock is not None:
                client.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            if direction == "srv2cli":
                receiver.attach(client)
                deadline_conn = time.perf_counter() + 2.0
                while server.connection(session_id) is None and time.perf_counter() < deadline_conn:
                    time.sleep(0.005)
                send_lane = _ServerSendLane(server, session_id)
            else:
                send_lane = client

            sender = TransferSender(send_lane, max_in_flight_bytes=window_bytes)
            stats = _instrument_sender_and_receiver(sender, receiver)

            item = FileItem(
                relative_path="payload.bin",
                item_type=ItemType.FILE,
                size=total_size,
                modified_ns=1_000_000_000,
                digest=digest,
            )
            manifest = Manifest.create([item], hash_algorithm="blake3")
            sources = {"payload.bin": _MemorySource(chunk_data, chunk_count, digest, "blake3")}

            if not with_com_reader:
                t0 = time.perf_counter()
                sender.send_job(manifest, sources, announce_manifest=True)
                elapsed = time.perf_counter() - t0
            else:
                # Mirror live Explorer streaming: announce manifest, start COM STA EnumWindows loop + MTA 64 KiB reader concurrently
                send_lane.send({"type": "manifest", "manifest": manifest.to_wire()})
                # Wait briefly until receiver created the job
                deadline_job = time.perf_counter() + 2.0
                while manifest.job_id not in receiver._jobs and time.perf_counter() < deadline_job:
                    time.sleep(0.005)
                receiver.record_stream_open(manifest.job_id, "payload.bin")

                adapter = WindowsExplorerAdapter()
                com_ready = threading.Event()
                com_stop = threading.Event()
                com_mta_done = threading.Event()
                holder: dict[str, object] = {}

                def sta_reader():
                    pythoncom.OleInitialize()
                    wrapped = None
                    try:
                        wrapped = open_callback_stream(
                            lambda off, cnt: receiver.read_range(manifest.job_id, "payload.bin", off, cnt),
                            total_size,
                            on_read=lambda off, cnt: receiver.record_stream_read(manifest.job_id, "payload.bin", off, cnt),
                        )
                        holder["stream"] = pythoncom.CoMarshalInterThreadInterfaceInStream(
                            pythoncom.IID_IStream, wrapped
                        )
                        com_ready.set()
                        while not com_stop.is_set():
                            pythoncom.PumpWaitingMessages()
                            adapter.list_windows()
                            time.sleep(0.005)
                        com_mta_done.wait(timeout=2.0)
                        for _ in range(5):
                            pythoncom.PumpWaitingMessages()
                            time.sleep(0.001)
                    except Exception as exc:
                        com_thread_err.append(f"STA {type(exc).__name__}: {exc}")
                        com_ready.set()
                    finally:
                        wrapped = None
                        holder.pop("stream", None)
                        pythoncom.CoUninitialize()

                def mta_reader():
                    pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
                    remote = None
                    read_bytes = 0
                    read_lat = []
                    try:
                        remote = pythoncom.CoGetInterfaceAndReleaseStream(
                            holder["stream"], pythoncom.IID_IStream
                        )
                        rt0 = time.perf_counter()
                        while read_bytes < total_size and (time.perf_counter() - rt0) < 4.0:
                            ts = time.perf_counter()
                            buf = remote.Read(64 * KiB)
                            read_lat.append((time.perf_counter() - ts) * 1000.0)
                            if not buf:
                                break
                            read_bytes += len(buf)
                        relapsed = time.perf_counter() - rt0
                        com_result["reader_bytes"] = read_bytes
                        com_result["reader_elapsed_s"] = round(relapsed, 4)
                        com_result["reader_mib_s"] = round((read_bytes / MiB) / relapsed, 3) if relapsed > 0 else 0.0
                        com_result["reader_call_ms"] = summarize_ms(read_lat)
                    except Exception as exc:
                        com_thread_err.append(f"MTA {type(exc).__name__}: {exc}")
                    finally:
                        remote = None
                        com_mta_done.set()
                        pythoncom.CoUninitialize()

                st = threading.Thread(target=sta_reader, daemon=True)
                st.start()
                com_ready.wait(timeout=5.0)
                mt = threading.Thread(target=mta_reader, daemon=True)
                mt.start()

                t0 = time.perf_counter()
                sender.send_job(manifest, sources, announce_manifest=False)
                elapsed = time.perf_counter() - t0

                mt.join(timeout=5.0)
                com_stop.set()
                st.join(timeout=3.0)
                receiver.record_stream_close(manifest.job_id, "payload.bin")

            # Clean finalized cache files for this job
            receiver.cancel_job(manifest.job_id, "ProfileCleanup")

            window_pct = (stats["window_wait_s"] / elapsed * 100.0) if elapsed > 0 else 0.0
            entry = {
                "direction": direction,
                "bytes": total_size,
                "elapsed_s": round(elapsed, 4),
                "mib_s": round((total_size / MiB) / elapsed, 2) if elapsed > 0 else 0.0,
                "window_mib": window_bytes / MiB,
                "default_client_nodelay": default_client_nodelay,
                "client_nodelay": client_nodelay,
                "client_sndbuf": client_sndbuf,
                "client_rcvbuf": client_rcvbuf,
                "simulated_rtt_ms": rtt_ms,
                "sender_window_wait_s": round(stats["window_wait_s"], 4),
                "sender_window_wait_pct": round(window_pct, 1),
                "ack_rtt_ms": summarize_ms(stats["ack_rtt_ms"]),
                "accept_chunk_ms": summarize_ms(stats["accept_chunk_ms"]),
            }
            if with_com_reader:
                entry["com_reader"] = com_result
                if com_thread_err:
                    entry["com_errors"] = com_thread_err
            results[name] = entry
        finally:
            if client is not None:
                client.close()
            if proxy is not None:
                proxy.stop()
            server.stop()
            shutil.rmtree(staging_sub, ignore_errors=True)

    return results


def stage6_small_files_folder(
    temp_root: Path,
    appdata_root: Path,
    file_count: int = 40,
    file_size_bytes: int = 16 * KiB,
) -> dict:
    """Measure multi-file folder transfer bottleneck (per-file window drain + os.fsync)."""
    id_dir = temp_root / "identity_stage6"
    identity = IdentityStore(id_dir, legacy_root=False).load_or_create()

    payload = os.urandom(file_size_bytes)
    h = new_hasher("blake3")
    h.update(payload)
    digest = h.hexdigest()

    items = [
        FileItem(
            relative_path=f"folder/file_{idx:03d}.dat",
            item_type=ItemType.FILE,
            size=file_size_bytes,
            modified_ns=1_000_000_000,
            digest=digest,
        )
        for idx in range(file_count)
    ]
    total_bytes = file_count * file_size_bytes
    results = {}

    for label, rtt_ms in (("small_files_rtt0ms", 0.0), ("small_files_rtt20ms", 20.0)):
        staging_sub = appdata_root / f"stage6_{label}"
        staging_sub.mkdir(parents=True, exist_ok=True)
        server = FileLaneServer(host="127.0.0.1", port=0, identity=identity)
        receiver = TransferReceiver(staging_sub, stream_close_grace=0.05)
        receiver.attach(server)
        proxy = None
        client = None
        finalize_ms: list[float] = []
        orig_complete_file = receiver.complete_file

        def wrapped_complete_file(job_id, rel_path):
            ts = time.perf_counter()
            res = orig_complete_file(job_id, rel_path)
            finalize_ms.append((time.perf_counter() - ts) * 1000.0)
            return res

        receiver.complete_file = wrapped_complete_file
        if hasattr(server, "_callbacks") and "file_complete" in server._callbacks:
            server._callbacks["file_complete"] = [
                lambda meta, pl: receiver.complete_file(meta["job_id"], meta["relative_path"])
            ]

        try:
            if not server.start():
                raise RuntimeError("FileLaneServer failed to start")
            target_port = server.port
            if rtt_ms > 0:
                proxy = LocalTcpLatencyProxy("127.0.0.1", server.port, rtt_ms)
                proxy.start()
                target_port = proxy.port

            token = secrets.token_urlsafe(24)
            session_id = f"prof6-{secrets.token_hex(4)}"
            server.offer_session(token, session_id=session_id)
            client = FileLaneClient(peer_identity=f"profile6-cli-{secrets.token_hex(4)}")
            client.connect("127.0.0.1", target_port, identity.fingerprint, token, session_id=session_id, timeout=5)
            sender = TransferSender(client)
            manifest = Manifest.create(items, hash_algorithm="blake3")
            sources = {
                item.relative_path: _MemorySource(payload, 1, digest, "blake3")
                for item in items
            }

            t0 = time.perf_counter()
            sender.send_job(manifest, sources, announce_manifest=True)
            elapsed = time.perf_counter() - t0
            receiver.cancel_job(manifest.job_id, "ProfileCleanup")

            results[label] = {
                "file_count": file_count,
                "file_size_bytes": file_size_bytes,
                "total_bytes": total_bytes,
                "simulated_rtt_ms": rtt_ms,
                "elapsed_s": round(elapsed, 4),
                "kib_s": round((total_bytes / KiB) / elapsed, 1) if elapsed > 0 else 0.0,
                "mib_s": round((total_bytes / MiB) / elapsed, 3) if elapsed > 0 else 0.0,
                "files_per_sec": round(file_count / elapsed, 1) if elapsed > 0 else 0.0,
                "finalize_file_ms": summarize_ms(finalize_ms),
            }
        finally:
            if client is not None:
                client.close()
            if proxy is not None:
                proxy.stop()
            server.stop()
            shutil.rmtree(staging_sub, ignore_errors=True)

    return results


def run_lan_server(host: str, port: int, token: str | None) -> int:
    tmp_dir = Path(tempfile.mkdtemp(prefix="conduit_lan_prof_"))
    staging_dir = tmp_dir / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    server = None
    try:
        identity = IdentityStore(tmp_dir / "identity", legacy_root=False).load_or_create()
        shared_token = token or secrets.token_urlsafe(24)
        session_id = f"lan-prof-{secrets.token_hex(4)}"

        server = FileLaneServer(host=host, port=port, identity=identity)
        receiver = TransferReceiver(staging_dir)
        receiver.attach(server)

        done_event = threading.Event()
        job_times: dict[str, dict] = {}
        orig_accept_manifest = receiver.accept_manifest
        orig_complete_job = receiver.complete_job

        def tracked_manifest(wire):
            m = orig_manifest = orig_accept_manifest(wire)
            if m is not None:
                job_times[m.job_id] = {"started": time.perf_counter(), "bytes": m.total_size}
            return orig_manifest

        def tracked_complete_job(job_id):
            res = orig_complete_job(job_id)
            info = job_times.get(job_id)
            if info is not None:
                dt = time.perf_counter() - info["started"]
                mib_s = (info["bytes"] / MiB) / dt if dt > 0 else 0.0
                print(
                    f"[LAN Server] Job {job_id[:8]} verified: "
                    f"{info['bytes'] / MiB:.1f} MiB in {dt:.3f}s = {mib_s:.2f} MiB/s"
                )
            receiver.cancel_job(job_id, "ProfileCleanup")
            return res

        receiver.accept_manifest = tracked_manifest
        receiver.complete_job = tracked_complete_job
        server.register_callback("profile_done", lambda meta, payload: done_event.set())

        if not server.start():
            print(f"Error: could not start FileLaneServer on {host}:{port}", file=sys.stderr)
            return 1

        server.offer_session(shared_token, session_id=session_id)
        lan_ip = _detect_lan_ip()
        print("Conduit File-Transfer LAN Profiler (Server)")
        print(f"Listening on {host}:{server.port} (LAN IP: {lan_ip})")
        print("Run this exact command on the other PC (client):")
        print()
        print(
            f"  venv\\Scripts\\python.exe scripts\\profile_file_transfer.py "
            f"--mode lan-client --host {lan_ip} --port {server.port} "
            f"--token {shared_token} --fingerprint {identity.fingerprint} "
            f"--session-id {session_id} --size-mb 32"
        )
        print()
        print("Waiting for client benchmark sweep (Ctrl+C to stop)...")
        try:
            while not done_event.wait(0.5):
                pass
        except KeyboardInterrupt:
            print("\nStopped by user.")
        return 0
    finally:
        if server is not None:
            server.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_lan_client(
    host: str,
    port: int,
    token: str | None,
    fingerprint: str | None,
    session_id: str | None,
    size_mb: int,
) -> int:
    if not host or host == "0.0.0.0":
        print("Error: --host <server-ip> is required in --mode lan-client", file=sys.stderr)
        return 2
    if not token or not fingerprint:
        print("Error: --token and --fingerprint from --mode lan-server are required", file=sys.stderr)
        return 2

    chunk_data = os.urandom(MAX_CHUNK_SIZE)
    chunk_count = max(1, (size_mb * MiB) // MAX_CHUNK_SIZE)
    total_size = chunk_count * MAX_CHUNK_SIZE
    h = new_hasher("blake3")
    for _ in range(chunk_count):
        h.update(chunk_data)
    digest = h.hexdigest()

    client = FileLaneClient(peer_identity=f"lan-profile-client-{secrets.token_hex(4)}")
    try:
        client.connect(host, port, fingerprint, token, session_id=session_id, timeout=5)
        sweeps = [
            ("baseline_1MiB_nodelay_off", 1 * MiB, False),
            ("nodelay_on_1MiB", 1 * MiB, True),
            ("nodelay_on_4MiB", 4 * MiB, True),
            ("nodelay_on_8MiB", 8 * MiB, True),
        ]
        print(f"Connected to {host}:{port}. Running {size_mb} MiB sweeps...\n")
        for label, window_bytes, nodelay in sweeps:
            if client.sock is not None:
                client.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1 if nodelay else 0)
            dummy_rx = TransferReceiver(Path(tempfile.gettempdir()) / f"conduit_lan_dummy_{secrets.token_hex(4)}")
            sender = TransferSender(client, max_in_flight_bytes=window_bytes)
            stats = _instrument_sender_and_receiver(sender, dummy_rx)
            item = FileItem(
                relative_path="lan_probe.bin",
                item_type=ItemType.FILE,
                size=total_size,
                modified_ns=1_000_000_000,
                digest=digest,
            )
            manifest = Manifest.create([item], hash_algorithm="blake3")
            sources = {"lan_probe.bin": _MemorySource(chunk_data, chunk_count, digest, "blake3")}
            t0 = time.perf_counter()
            sender.send_job(manifest, sources, announce_manifest=True)
            elapsed = time.perf_counter() - t0
            mib_s = (total_size / MiB) / elapsed if elapsed > 0 else 0.0
            rtt = summarize_ms(stats["ack_rtt_ms"])
            wait_pct = (stats["window_wait_s"] / elapsed * 100.0) if elapsed > 0 else 0.0
            print(
                f"{label:28} -> {mib_s:6.2f} MiB/s ({elapsed:.2f}s) | "
                f"window_wait={wait_pct:5.1f}% | ack_rtt p50={rtt['p50_ms']:.2f}ms p95={rtt['p95_ms']:.2f}ms max={rtt['max_ms']:.2f}ms"
            )
        client.send({"type": "profile_done"})
        return 0
    finally:
        client.close()


def run_local_profile(size_mb: int, staging_dir: Path | None, json_out: Path | None) -> int:
    temp_root = Path(tempfile.mkdtemp(prefix="conduit_profile_"))
    appdata_root = staging_dir or _default_appdata_staging_root()
    appdata_created = not appdata_root.exists()
    appdata_root.mkdir(parents=True, exist_ok=True)

    try:
        t_all = time.perf_counter()
        print("Conduit File-Transfer Pipeline Profiler (Local Mode)")
        print(f"Temp root:    {temp_root}")
        print(f"Staging root: {appdata_root}\n")

        timer_info = probe_windows_timer()
        s50 = timer_info["sleep_5ms_stats"]
        print(
            f"[Timer] OS resolution: current={timer_info.get('nt_current_ms', '?')} ms "
            f"(min={timer_info.get('nt_min_ms', '?')} ms, max={timer_info.get('nt_max_ms', '?')} ms) | "
            f"sleep(5ms) actual p50={s50['p50_ms']} ms p95={s50['p95_ms']} ms max={s50['max_ms']} ms"
        )

        print(f"\n[Stage 1] Manifest hashing ({size_mb} MiB incompressible .bin)...")
        s1 = stage1_manifest_hashing(temp_root, size_mb)
        for algo, info in s1.items():
            print(f"  {algo:8}: {info['mib_s']:8.2f} MiB/s ({info['elapsed_s']:.4f} s)")

        print("\n[Stage 2] Chunk compression (16 MiB, 256 KiB chunks, zlib level=1)...")
        s2 = stage2_compression(min(16, max(4, size_mb // 2)))
        for name, info in s2.items():
            print(
                f"  {name:32} should={str(info['should_compress']):5} ratio={info['wire_ratio']:.3f} "
                f"enc={info['encode_mib_s']:7.1f} MiB/s dec={info['decode_mib_s']:7.1f} MiB/s"
            )

        print("\n[Stage 3] StagedFile write & concurrent read_available contention...")
        s3 = stage3_staging(temp_root, appdata_root, write_mb=min(16, max(8, size_mb // 2)))
        for label, info in s3["pure_write"].items():
            print(
                f"  pure_write ({label:17}): {info['write_mib_s']:7.2f} MiB/s "
                f"(chunk p95={info['chunk_write_ms']['p95_ms']} ms, finalize={info['finalize_ms']} ms)"
            )
        for label, info in s3["concurrent_read_available"].items():
            print(
                f"  concurrent {label:11}: read={info['read_mib_s']:7.2f} MiB/s "
                f"amp={info['decrypt_amplification']:5.1f}x calls={info['open_close_calls']:4} "
                f"read_p95={info['read_call_ms']['p95_ms']:6.2f} ms lock_wait_p95={info['lock_acquire_wait_ms']['p95_ms']:6.2f} ms"
            )

        print("\n[Stage 4] COM STA IStream.Read() + VirtualPastePublisher pump...")
        s4 = stage4_com_sta(appdata_root)
        lw = s4["list_windows_probe"]
        print(
            f"  EnumWindows(): avg={lw['avg_windows']} windows | "
            f"p50={lw['latency_ms']['p50_ms']} ms p95={lw['latency_ms']['p95_ms']} ms max={lw['latency_ms']['max_ms']} ms"
        )
        for mode, sizes in s4["com_pump_matrix"].items():
            parts = " | ".join(f"{sz}={d['mib_s']:6.2f} MiB/s" for sz, d in sizes.items())
            print(f"  {mode:28}: {parts}")
        for sz, d in s4["compound_enum_plus_staged_file"].items():
            print(
                f"  compound_enum+staged ({sz:5}) : {d['mib_s']:6.2f} MiB/s "
                f"(read p50={d['read_call_ms']['p50_ms']} ms, enums={d['enum_windows_calls']})"
            )

        print("\n[Stage 5] Full End-to-End TLS FileLane + TransferSender/Receiver...")
        s5 = stage5_end_to_end_tls(temp_root, appdata_root, xfer_mb=min(8, max(4, size_mb // 4)))
        first_s5 = next(iter(s5.values()), None)
        if first_s5 is not None:
            print(
                f"  Socket audit: FileLaneClient default TCP_NODELAY={first_s5['default_client_nodelay']}, "
                f"SO_SNDBUF={first_s5['client_sndbuf']} B, SO_RCVBUF={first_s5['client_rcvbuf']} B"
            )
        for name, info in s5.items():
            line = (
                f"  {name:37}: {info['mib_s']:6.2f} MiB/s ({info['elapsed_s']:.3f}s) | "
                f"wait={info['sender_window_wait_pct']:5.1f}% | "
                f"ack_p50={info['ack_rtt_ms']['p50_ms']:5.2f}ms p95={info['ack_rtt_ms']['p95_ms']:6.2f}ms"
            )
            if "com_reader" in info:
                cr = info["com_reader"]
                line += f" | COM_64KiB={cr.get('reader_mib_s', 0)} MiB/s"
            print(line)

        print("\n[Stage 6] Multi-file small-file folder transfer (40 x 16 KiB, per-file drain + os.fsync)...")
        s6 = stage6_small_files_folder(temp_root, appdata_root, file_count=40, file_size_bytes=16 * KiB)
        for name, info in s6.items():
            fin = info["finalize_file_ms"]
            print(
                f"  {name:24}: {info['kib_s']:7.1f} KiB/s ({info['mib_s']:.3f} MiB/s) | "
                f"{info['files_per_sec']:5.1f} files/s ({info['elapsed_s']:.2f}s) | "
                f"finalize(fsync) p50={fin['p50_ms']:.1f}ms p95={fin['p95_ms']:.1f}ms"
            )

        total_elapsed = round(time.perf_counter() - t_all, 2)
        print(f"\nCompleted full local profile in {total_elapsed:.2f}s.")

        payload = {
            "mode": "local",
            "size_mb": size_mb,
            "total_elapsed_s": total_elapsed,
            "timer_probe": timer_info,
            "stage1_manifest_hashing": s1,
            "stage2_compression": s2,
            "stage3_staging": s3,
            "stage4_com_sta": s4,
            "stage5_end_to_end_tls": s5,
            "stage6_small_files_folder": s6,
        }
        if json_out is not None:
            json_out.parent.mkdir(parents=True, exist_ok=True)
            json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            print(f"Wrote JSON profile report to {json_out}")
        return 0
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
        if staging_dir is None or appdata_created:
            shutil.rmtree(appdata_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Profile Conduit file transfer pipeline stages (local or two-PC LAN)."
    )
    parser.add_argument(
        "--mode",
        choices=("local", "lan-server", "lan-client"),
        default="local",
        help="Profiling mode (default: local)",
    )
    parser.add_argument(
        "--size-mb",
        type=int,
        default=32,
        help="Baseline payload size in MiB (default: 32; slow sub-cases are capped).",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Listen host for lan-server or target IP for lan-client.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5099,
        help="TCP port for LAN mode (default: 5099).",
    )
    parser.add_argument("--token", default=None, help="Shared LAN session token.")
    parser.add_argument("--fingerprint", default=None, help="Server cert SHA-256 hex fingerprint.")
    parser.add_argument("--session-id", default=None, help="LAN session identifier.")
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=None,
        help="Optional custom staging dir (default: AppData Conduit transfers temp subfolder).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to save full JSON telemetry.",
    )
    args = parser.parse_args(argv)

    if args.mode == "local":
        return run_local_profile(max(4, args.size_mb), args.staging_dir, args.json_out)
    if args.mode == "lan-server":
        return run_lan_server(args.host, args.port, args.token)
    return run_lan_client(
        args.host, args.port, args.token, args.fingerprint, args.session_id, max(4, args.size_mb)
    )


if __name__ == "__main__":
    raise SystemExit(main())
