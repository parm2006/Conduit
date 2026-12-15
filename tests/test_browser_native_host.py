import io
import json
import os
from pathlib import Path
import queue
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
import threading

from app.browser_handoff.desktop import _windows_parent_identity, verify_native_host_parent
from app.browser_handoff.local_bridge import DesktopBridge
from app.browser_handoff.native_host import (
    MAX_NATIVE_MESSAGE_BYTES,
    NativeMessageError,
    NativeHost,
    read_message,
    write_message,
)


class ShortReadStream(io.BytesIO):
    def read(self, size=-1):
        if size > 1:
            size = 1
        return super().read(size)


class NativeFramingTests(unittest.TestCase):
    def test_reads_little_endian_json_with_partial_reads(self):
        encoded = b'{"type":"hello"}'
        stream = ShortReadStream(struct.pack("<I", len(encoded)) + encoded)

        self.assertEqual(read_message(stream), {"type": "hello"})

    def test_rejects_oversize_before_reading_payload(self):
        stream = io.BytesIO(struct.pack("<I", MAX_NATIVE_MESSAGE_BYTES + 1))

        with self.assertRaisesRegex(NativeMessageError, "too_large"):
            read_message(stream)

    def test_rejects_truncated_multibyte_json(self):
        payload = '{"label":"é"}'.encode("utf-8")[:-1]
        stream = io.BytesIO(struct.pack("<I", len(payload)) + payload)

        with self.assertRaisesRegex(NativeMessageError, "invalid_json"):
            read_message(stream)

    def test_write_emits_only_one_binary_frame(self):
        stream = io.BytesIO()

        write_message(stream, {"type": "result", "opened_count": 1})

        payload = stream.getvalue()
        self.assertEqual(struct.unpack("<I", payload[:4])[0], len(payload) - 4)
        self.assertEqual(json.loads(payload[4:]), {"type": "result", "opened_count": 1})


class FakeBridge:
    def __init__(self, incoming=()):
        self.incoming = iter(incoming)
        self.connected = []
        self.sent = []
        self.closed = False

    def connect(self, hello):
        self.connected.append(hello)
        return True

    def receive(self):
        return next(self.incoming)

    def send(self, message):
        self.sent.append(message)
        return True

    def close(self):
        self.closed = True


class NativeHostTests(unittest.TestCase):
    def test_desktop_disconnect_is_reported_without_waiting_for_more_browser_input(self):
        stdout = io.BytesIO()
        NativeHost._relay_desktop_messages(FakeBridge(incoming=(None,)), stdout, threading.Lock(), threading.Event())
        stdout.seek(0)
        self.assertEqual(read_message(stdout), {"type": "browser_handoff_error", "reason": "bridge_disconnected"})

    def test_console_entrypoint_uses_binary_stdout_and_never_echoes_url_on_disconnect(self):
        payload = json.dumps({
            "type": "browser_handoff_hello", "browser_instance_id": "instance-1",
            "url": "https://secret.example/never-log-this",
        }, separators=(",", ":")).encode("utf-8")
        script = Path(__file__).resolve().parents[1] / "scripts" / "conduit_browser_host.py"
        pipe = rf"\\.\pipe\Conduit-test-{uuid.uuid4().hex}"
        command = (
            "import runpy; from unittest.mock import patch; "
            f"p = patch('app.browser_handoff.local_bridge.default_pipe_name', return_value={pipe!r}); "
            f"p.start(); runpy.run_path({str(script)!r}, run_name='__main__')"
        )
        completed = subprocess.run(
            [sys.executable, "-c", command],
            input=struct.pack("<I", len(payload)) + payload,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=5,
        )

        self.assertEqual(completed.returncode, 0)
        self.assertNotIn(b"secret.example", completed.stdout + completed.stderr)
        self.assertEqual(read_message(io.BytesIO(completed.stdout)), {
            "type": "browser_handoff_error", "reason": "bridge_disconnected",
        })

    def test_disconnected_host_returns_bounded_error_without_payload_echo(self):
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        write_message(stdin, {
            "type": "browser_handoff_hello", "browser_instance_id": "instance-1",
            "url": "https://secret.example",
        })
        stdin.seek(0)

        exit_code = NativeHost(lambda: None).run(stdin, stdout)

        stdout.seek(0)
        self.assertEqual(exit_code, 0)
        self.assertEqual(read_message(stdout), {
            "type": "browser_handoff_error", "reason": "bridge_disconnected"
        })

    def test_relays_only_after_hello_and_never_writes_diagnostics_to_stdout(self):
        bridge = FakeBridge(incoming=({"type": "browser_handoff_request"},))
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        for message in (
            {"type": "browser_handoff_hello", "browser_instance_id": "instance-1"},
            {"type": "browser_handoff_result", "opened_count": 1},
        ):
            write_message(stdin, message)
        stdin.seek(0)

        exit_code = NativeHost(
            lambda: bridge, host_pid=lambda: 42, parent_identity=lambda: (77, 88)
        ).run(stdin, stdout)

        stdout.seek(0)
        self.assertEqual(exit_code, 0)
        self.assertEqual(bridge.connected, [{
            "type": "bridge_hello", "browser_instance_id": "instance-1", "host_pid": 42,
            "browser_process_id": 77, "browser_process_created": 88,
        }])
        self.assertEqual(bridge.sent, [{"type": "browser_handoff_result", "opened_count": 1}])
        self.assertEqual(read_message(stdout), {"type": "browser_handoff_request"})
        self.assertTrue(bridge.closed)


@unittest.skipUnless(os.name == "nt", "Windows native host required")
class NativeCppBrowserHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._root = Path(__file__).resolve().parents[1]
        cls._temp_dir = None
        prebuilt = cls._root / "dist" / "ConduitBrowserHost.exe"
        if prebuilt.is_file():
            cls.host_exe = prebuilt
            return
        cls._temp_dir = tempfile.TemporaryDirectory()
        cls.host_exe = Path(cls._temp_dir.name) / "ConduitBrowserHost.exe"
        script = cls._root / "scripts" / "build_browser_host.ps1"
        result = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script),
                "-OutputPath", str(cls.host_exe),
                "-PythonPath", sys.executable,
                "-SkipDefenderScan",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to compile ConduitBrowserHost.exe: {result.stdout}\n{result.stderr}"
            )

    @classmethod
    def tearDownClass(cls):
        if cls._temp_dir is not None:
            cls._temp_dir.cleanup()

    @staticmethod
    def _frame(message):
        payload = json.dumps(message, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return struct.pack("<I", len(payload)) + payload

    def _run_host(self, raw_stdin, *extra_args, timeout=6):
        pipe = rf"\\.\pipe\ConduitBrowserHandoffTest-{uuid.uuid4().hex}"
        args = [str(self.host_exe)]
        if extra_args:
            args.extend(extra_args)
        else:
            args.extend(["--conduit-pipe", pipe])
        return subprocess.run(
            args,
            input=raw_stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )

    def test_relay_imports_no_process_enumeration_or_process_handle_apis(self):
        # Keep the shipped relay free of the process-scanning imports that
        # antivirus ML heuristics weigh heavily in small unsigned binaries.
        import pefile

        pe = pefile.PE(str(self.host_exe))
        try:
            imported = {
                (entry.dll.decode("ascii").lower(), item.name.decode("ascii"))
                for entry in pe.DIRECTORY_ENTRY_IMPORT
                for item in entry.imports
                if item.name
            }
        finally:
            pe.close()
        self.assertEqual({dll for dll, _name in imported}, {"kernel32.dll"})
        names = {name for _dll, name in imported}
        for forbidden in (
            "CreateToolhelp32Snapshot", "Process32FirstW", "Process32NextW",
            "OpenProcess", "GetProcessTimes",
        ):
            self.assertNotIn(forbidden, names)

    def test_disconnected_pipe_emits_error_and_never_echoes_url(self):
        raw = self._frame({
            "type": "browser_handoff_hello",
            "browser_instance_id": "cpp-instance-1",
            "url": "https://secret.example/do-not-log",
        })
        completed = self._run_host(raw)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn(b"secret.example", completed.stdout + completed.stderr)
        self.assertEqual(
            read_message(io.BytesIO(completed.stdout)),
            {"type": "browser_handoff_error", "reason": "bridge_disconnected"},
        )

    def test_validates_hello_and_browser_instance_id_before_connecting(self):
        raw = (
            self._frame({"type": "not_hello", "browser_instance_id": "id-1"}) +
            self._frame({"type": "browser_handoff_hello", "browser_instance_id": ""}) +
            self._frame({"type": "browser_handoff_hello", "browser_instance_id": 123}) +
            self._frame({"type": "browser_handoff_hello", "browser_instance_id": "x" * 257})
        )
        completed = self._run_host(raw)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        stream = io.BytesIO(completed.stdout)
        self.assertEqual(read_message(stream), {"type": "browser_handoff_error", "reason": "hello_required"})
        self.assertEqual(read_message(stream), {"type": "browser_handoff_error", "reason": "invalid_browser_instance"})
        self.assertEqual(read_message(stream), {"type": "browser_handoff_error", "reason": "invalid_browser_instance"})
        self.assertEqual(read_message(stream), {"type": "browser_handoff_error", "reason": "invalid_browser_instance"})

    def test_rejects_oversize_truncated_utf8_and_non_object_frames(self):
        oversize = struct.pack("<I", MAX_NATIVE_MESSAGE_BYTES + 1)
        res_oversize = self._run_host(oversize)
        self.assertEqual(res_oversize.returncode, 1)
        self.assertEqual(res_oversize.stdout, b"")
        self.assertIn(b"frame_too_large", res_oversize.stderr)

        truncated_utf8 = '{"url":"https://secret.example/é"}'.encode("utf-8")[:-2]
        res_json = self._run_host(struct.pack("<I", len(truncated_utf8)) + truncated_utf8)
        self.assertEqual(res_json.returncode, 1)
        self.assertEqual(res_json.stdout, b"")
        self.assertNotIn(b"secret.example", res_json.stderr)
        self.assertIn(b"invalid_json", res_json.stderr)

        non_object = b"[1,2,3]"
        res_array = self._run_host(struct.pack("<I", len(non_object)) + non_object)
        self.assertEqual(res_array.returncode, 1)
        self.assertEqual(res_array.stdout, b"")
        self.assertIn(b"invalid_message", res_array.stderr)

    def test_rejects_unsafe_custom_pipe_arguments(self):
        for bad_pipe in (
            r"\\.\pipe\NotConduit-123",
            r"\\.\pipe\ConduitBrowserHandoffTest-..\evil",
            r"\\.\pipe\ConduitBrowserHandoffTest-a\b",
        ):
            with self.subTest(bad_pipe=bad_pipe):
                completed = self._run_host(b"", "--conduit-pipe", bad_pipe)
                self.assertEqual(completed.returncode, 1)
                self.assertEqual(completed.stdout, b"")
                self.assertIn(b"invalid_pipe_name", completed.stderr)

    def test_duplex_relay_passes_parent_verifier_and_reports_desktop_disconnect(self):
        pipe_name = rf"\\.\pipe\ConduitBrowserHandoffTest-{uuid.uuid4().hex}"
        delivered = queue.Queue()
        connected = queue.Queue()
        ready = threading.Event()
        bridge = DesktopBridge(
            pipe_name=pipe_name,
            on_message=lambda connection, message: delivered.put(message),
            identity_verifier=verify_native_host_parent,
            identity_resolver=_windows_parent_identity,
            on_connected=connected.put,
            on_ready=ready.set,
        )
        bridge.start()
        self.assertTrue(ready.wait(3))

        proc = subprocess.Popen(
            [str(self.host_exe), "--conduit-pipe", pipe_name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            proc.stdin.write(self._frame({
                "type": "browser_handoff_hello",
                "browser_instance_id": "cpp-duplex-1",
            }))
            proc.stdin.flush()

            ready_msg = read_message(proc.stdout)
            self.assertEqual(ready_msg["type"], "bridge_ready")
            epoch = ready_msg["bridge_epoch"]
            self.assertTrue(epoch)

            connection = connected.get(timeout=3)
            self.assertEqual(connection.hello.browser_process_id, os.getpid())

            caps = {
                "type": "browser_handoff_capabilities",
                "browser_instance_id": "cpp-duplex-1",
                "receiver_epoch": epoch,
            }
            proc.stdin.write(self._frame(caps))
            proc.stdin.flush()
            self.assertEqual(delivered.get(timeout=3), caps)

            meta_req = {"type": "browser_handoff_metadata_request", "request_id": "req-42"}
            self.assertTrue(connection.send(meta_req))
            self.assertEqual(read_message(proc.stdout), meta_req)

            bridge.stop()
            disconnect_msg = read_message(proc.stdout)
            self.assertEqual(
                disconnect_msg,
                {"type": "browser_handoff_error", "reason": "bridge_disconnected"},
            )
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=3), 0)
            self.assertEqual(proc.stderr.read(), b"")
        finally:
            bridge.stop()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
