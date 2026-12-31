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
    "app.updater",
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

            _verify_updater_helpers(tmp_path)
            _verify_configured_network_udp(tmp_path)

        import re
        from app.version import get_build_commit, release_channel_label

        commit = get_build_commit()
        if getattr(sys, "frozen", False):
            if not commit or not re.fullmatch(r"[0-9a-f]{7}", commit):
                raise RuntimeError(f"Missing or invalid embedded build commit: {commit!r}")
            channel_text = release_channel_label()
            if f"({commit})" not in channel_text:
                raise RuntimeError(f"release_channel_label() omitted commit {commit}: {channel_text!r}")

        elapsed_ms = int((time.monotonic() - started) * 1000)
        message = (
            "CONDUIT_SELF_TEST_OK "
            f"lazy={len(lazy_names)} modules={len(CRITICAL_MODULES)} "
            f"port={base_port} commit={commit or 'unknown'} elapsed_ms={elapsed_ms}"
        )
        _write_result(args.result_file, message)
        return 0
    except Exception:
        message = "CONDUIT_SELF_TEST_FAILED\n" + traceback.format_exc()
        _write_result(args.result_file, message)
        return 1


def _verify_updater_helpers(tmp_path: Path) -> None:
    import hashlib

    from app.updater import Download, _clean_installer_env, select_update, verified_installer

    asset_name = "Conduit-v7.3.5-Setup.exe"
    base_url = "https://github.com/parm2006/Conduit/releases/download/v7.3.5/"
    releases = [
        {
            "tag_name": "v7.3.5",
            "prerelease": False,
            "draft": False,
            "assets": [
                {"name": asset_name, "size": 9, "browser_download_url": base_url + asset_name},
                {"name": "SHA256SUMS.txt", "browser_download_url": base_url + "SHA256SUMS.txt"},
            ],
        }
    ]
    if select_update(releases, "7.3.5") is not None:
        raise RuntimeError("select_update unexpectedly selected same version without allow_same_version")
    forced = select_update(releases, "7.3.5", allow_same_version=True)
    if forced is None or forced.version != "7.3.5":
        raise RuntimeError("select_update failed to select same version for force update")
    cleaned = _clean_installer_env({"SystemRoot": r"C:\Windows", "_MEIPASS": r"C:\Temp\_MEI1"})
    if "_MEIPASS" in cleaned or cleaned.get("PYINSTALLER_RESET_ENVIRONMENT") != "1":
        raise RuntimeError("_clean_installer_env did not strip PyInstaller variables")
    fake_installer = tmp_path / asset_name
    payload = b"installer"
    fake_installer.write_bytes(payload)
    download = Download(fake_installer, hashlib.sha256(payload).hexdigest(), len(payload))
    if verified_installer(download) != fake_installer:
        raise RuntimeError("verified_installer did not return verified installer path")


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _verify_configured_network_udp(tmp_path: Path) -> None:
    from app.configured_networks import (
        ConfiguredMember,
        ConfiguredNetwork,
        ConfiguredNetworkStore,
        generate_network_id,
        generate_network_key,
    )
    from app.network_watcher import ConfiguredNetworkPresenceEngine, discover_configured_network_server

    srv_store = ConfiguredNetworkStore(tmp_path / "cn_srv")
    cli_store = ConfiguredNetworkStore(tmp_path / "cn_cli")
    _srv_priv, srv_pub = srv_store.load_or_create_signing_key()
    _cli_priv, cli_pub = cli_store.load_or_create_signing_key()
    network = ConfiguredNetwork(
        network_id=generate_network_id(),
        name="SelfTest Pair",
        network_key=generate_network_key(),
        port=28903,
        members=(
            ConfiguredMember("windows:srv", "SelfTestSrv", "server", srv_pub, "a1" * 32),
            ConfiguredMember("windows:cli", "SelfTestCli", "client", cli_pub, "b2" * 32),
        ),
    )
    srv_store.upsert_network(network)
    cli_store.upsert_network(network)

    srv_port = _free_udp_port()
    cli_port = _free_udp_port()
    srv_verified = threading.Event()
    cli_verified = threading.Event()
    srv_engine = ConfiguredNetworkPresenceEngine(
        store=srv_store,
        local_machine_id="windows:srv",
        on_peer_verified=lambda _n, _m, _ip, **_kw: srv_verified.set(),
        bind_host="127.0.0.1",
        bind_port_override=srv_port,
        peer_port_override=cli_port,
        target_host="127.0.0.1",
        allow_loopback=True,
        enable_system_monitors=False,
        burst_offsets=(0.0,),
    )
    cli_engine = ConfiguredNetworkPresenceEngine(
        store=cli_store,
        local_machine_id="windows:cli",
        on_peer_verified=lambda _n, _m, _ip, **_kw: cli_verified.set(),
        bind_host="127.0.0.1",
        bind_port_override=cli_port,
        peer_port_override=srv_port,
        target_host="127.0.0.1",
        allow_loopback=True,
        enable_system_monitors=False,
        burst_offsets=(0.0,),
    )
    try:
        if not srv_engine.start(send_initial_burst=False, reason="self_test"):
            raise RuntimeError("ConfiguredNetworkPresenceEngine server failed to start")
        if not cli_engine.start(send_initial_burst=True, reason="self_test"):
            raise RuntimeError("ConfiguredNetworkPresenceEngine client failed to start")
        if not (srv_verified.wait(timeout=3.0) and cli_verified.wait(timeout=3.0)):
            raise RuntimeError(
                "Configured-network UDP mutual verification timed out "
                f"(srv={srv_verified.is_set()}, cli={cli_verified.is_set()})"
            )
        cli_engine.stop()
        srv_engine.stop()
        # Use a fresh listening watcher (real watchers stop and yield immediately
        # after verifying a peer, so they never sit in post-verify cooldown).
        srv_verified2 = threading.Event()
        srv_port2 = _free_udp_port()
        srv_engine = ConfiguredNetworkPresenceEngine(
            store=srv_store,
            local_machine_id="windows:srv",
            on_peer_verified=lambda _n, _m, _ip, **_kw: srv_verified2.set(),
            bind_host="127.0.0.1",
            bind_port_override=srv_port2,
            peer_port_override=cli_port,
            target_host="127.0.0.1",
            allow_loopback=True,
            enable_system_monitors=False,
            burst_offsets=(0.0,),
        )
        if not srv_engine.start(send_initial_burst=False, reason="self_test_discover"):
            raise RuntimeError("ConfiguredNetworkPresenceEngine server watcher failed to restart")
        discovered_ip, peer_ready = discover_configured_network_server(
            cli_store,
            network,
            "windows:cli",
            timeout=2.0,
            bind_host="127.0.0.1",
            target_host="127.0.0.1",
            peer_port_override=srv_port2,
            allow_loopback=True,
        )
        if discovered_ip != "127.0.0.1" or peer_ready is not False:
            raise RuntimeError(
                f"discover_configured_network_server returned unexpected result "
                f"(ip={discovered_ip!r}, ready={peer_ready!r})"
            )
        if not srv_verified2.wait(timeout=2.0):
            raise RuntimeError("discover_configured_network_server did not wake server watcher")
    finally:
        cli_engine.stop()
        srv_engine.stop()
