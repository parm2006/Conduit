"""Headless runtime self-test for frozen Conduit.exe release builds."""

from __future__ import annotations

import argparse
import importlib
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import threading
import time
import traceback
from types import SimpleNamespace

CRITICAL_MODULES = (
    "app.server",
    "app.client",
    "app.network",
    "app.wire_stealth",
    "app.input_handler",
    "app.clipboard_handler",
    "app.windows_clipboard",
    "app.windows_virtual_files",
    "app.file_transfer.controller",
    "app.file_transfer.transport",
    "app.browser_handoff.coordinator",
    "app.remote_video",
    "app.configured_networks",
    "app.network_watcher",
    "app.configured_networks_panel",
    "app.update_panel",
    "app.update_navigation",
    "app.startup_panel",
    "app.ip_panel",
    "app.video_panel",
    "win32api",
    "win32clipboard",
    "win32con",
    "win32event",
    "win32file",
    "win32gui",
    "win32pipe",
    "win32process",
    "win32security",
    "win32ts",
    "win32ui",
    "win32com.client",
    "win32com.shell.shell",
    "pythoncom",
    "pywintypes",
    "blake3",
    "cryptography",
    "pynput.keyboard",
    "pynput.mouse",
)


class _NoopClipboard:
    def start(self):
        return None

    def stop(self):
        return None

    def start_polling(self):
        return None

    def stop_polling(self):
        return None

    def clear(self):
        return None

    def begin_internal_change(self):
        return None

    def end_internal_change(self, _suppress=False):
        return None

    def set_on_change(self, _callback):
        return None

    def inject(self, _payload):
        return False

    def read_file_selection(self):
        return []


class _NoopInputHandler:
    def __init__(self):
        self.screen_width = 1920
        self.screen_height = 1080
        self.client_edge = None
        self.mouse = SimpleNamespace(position=(0, 0))

    def start_edge_detection(self):
        return None

    def stop(self):
        return None

    def stop_keyboard_capture(self):
        return None

    def stop_mouse_button_capture(self):
        return None

    def start_keyboard_capture(self):
        return None

    def start_mouse_button_capture(self):
        return None

    def set_screen_size(self, width, height):
        self.screen_width = width
        self.screen_height = height

    def inject_position(self, x, y):
        self.mouse.position = (x, y)
        return (x, y)

    def inject_move(self, _dx, _dy):
        return None

    def inject_click(self, _button_name, _pressed):
        return None

    def inject_scroll(self, _dx, _dy):
        return None

    def inject_key_press(self, _key_data):
        return None

    def inject_key_release(self, _key_data):
        return None

    def release_all_keys(self):
        return None

    def release_all_injected_keys(self):
        return None

    def register_callback(self, *_args, **_kwargs):
        return None

    def clear_topology_edges(self):
        return None

    def configure_topology_edges(self, *_args, **_kwargs):
        return None

    def set_client_topology_edge(self, *_args, **_kwargs):
        return None

    def set_client_topology_edges(self, *_args, **_kwargs):
        return None

    def set_layout(self, *_args, **_kwargs):
        return None

    def check_edge_hit(self, _x, _y):
        return False


class _NoopHotkeyMonitor:
    def start(self):
        return None

    def stop(self):
        return None


def _find_free_port_block(host: str = "0.0.0.0") -> int:
    for _ in range(128):
        base = 35000 + secrets.randbelow(12000)
        sockets = []
        try:
            for offset in (0, 1, 2):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind((host, base + offset))
                sockets.append(sock)
            udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp_sock.bind((host, base + 3))
            sockets.append(udp_sock)
            return base
        except OSError:
            continue
        finally:
            for sock in sockets:
                try:
                    sock.close()
                except OSError:
                    pass
    raise RuntimeError("Could not find a free consecutive 4-port block")


def _write_result(result_file: Path | None, text: str) -> None:
    if result_file is not None:
        result_file.parent.mkdir(parents=True, exist_ok=True)
        result_file.write_text(text, encoding="utf-8")
    if sys.stderr is not None:
        sys.stderr.write(text + ("\n" if not text.endswith("\n") else ""))


def run_self_test(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="Conduit --conduit-self-test")
    parser.add_argument("--result-file", type=Path, default=None)
    args = parser.parse_args(list(arguments or ()))

    started = time.monotonic()
    try:
        from app import gui as gui_module

        lazy_names = sorted(gui_module._LAZY_IMPORTS)
        for name in lazy_names:
            gui_module._resolve(name)

        for module_name in CRITICAL_MODULES:
            importlib.import_module(module_name)

        from app.client import ConduitClient
        from app.server import ConduitServer
        from app.trust import PeerTrustStore

        previous_local_app_data = os.environ.get("LOCALAPPDATA")
        server = None
        client = None
        with tempfile.TemporaryDirectory(prefix="conduit-self-test-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            os.environ["LOCALAPPDATA"] = str(tmp_path)
            try:
                base_port = _find_free_port_block()
                password = secrets.token_urlsafe(18)
                trust_store = PeerTrustStore(tmp_path / "peers")

                server = ConduitServer(password=password, port=base_port)
                client = ConduitClient(
                    password=password,
                    fingerprint_approval=lambda _fp, _peer: True,
                    trust_store=trust_store,
                    lane_timeout=10.0,
                )

                # Replace hardware-touching components only so the live loopback
                # test never mutates the host's clipboard, mouse, or keyboard.
                server.clipboard = _NoopClipboard()
                server.input_handler = _NoopInputHandler()
                server.global_hotkey_monitor = _NoopHotkeyMonitor()
                client.clipboard = _NoopClipboard()
                client.input_handler = _NoopInputHandler()
                client.global_hotkey_monitor = _NoopHotkeyMonitor()

                if not server.start():
                    raise RuntimeError(f"ConduitServer.start() returned False on port {base_port}")

                done = threading.Event()
                outcome: dict[str, object] = {}

                def _on_done(success, error_msg):
                    outcome["success"] = success
                    outcome["error_msg"] = error_msg
                    done.set()

                client.connect("127.0.0.1", base_port, _on_done)
                if not done.wait(10.0):
                    raise RuntimeError("ConduitClient.connect() timed out after 10.0s")
                if (outcome.get("success"), outcome.get("error_msg")) != (True, None):
                    raise RuntimeError(
                        f"ConduitClient.connect() failed: success={outcome.get('success')!r} "
                        f"error={outcome.get('error_msg')!r}"
                    )

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    ready_count = len(server.session_registry.ready_sessions())
                    if ready_count == 1 and client._all_lanes_live():
                        break
                    time.sleep(0.05)
                else:
                    raise RuntimeError(
                        "Loopback session did not become ready on all lanes "
                        f"(ready={len(server.session_registry.ready_sessions())}, "
                        f"all_lanes_live={client._all_lanes_live()})"
                    )
            finally:
                if client is not None:
                    try:
                        client.disconnect()
                    except Exception:
                        pass
                if server is not None:
                    try:
                        server.stop()
                    except Exception:
                        pass
                if previous_local_app_data is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = previous_local_app_data

        elapsed_ms = int((time.monotonic() - started) * 1000)
        message = (
            "CONDUIT_SELF_TEST_OK "
            f"lazy={len(lazy_names)} modules={len(CRITICAL_MODULES)} "
            f"port={base_port} elapsed_ms={elapsed_ms}"
        )
        _write_result(args.result_file, message)
        return 0
    except Exception:
        message = "CONDUIT_SELF_TEST_FAILED\n" + traceback.format_exc()
        _write_result(args.result_file, message)
        return 1
