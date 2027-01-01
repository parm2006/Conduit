import customtkinter as ctk
from app.keyboard_navigation import install_keyboard_navigation
import importlib
import logging
import queue
import secrets
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from tkinter import messagebox

from app.file_transfer.toast import TransferToast
from app.pairing_dialog import PairingApprovalController
from app.safe_errors import error_name, public_error_message
from app.error_codes import (
    CLIENT_CONNECTION_FAILED,
    CLIENT_DISPLAYS_CHANGED,
    CLIENT_DISPLAY_RESCAN_FAILED,
    CLIENT_DISPLAY_RESCAN_TIMEOUT,
    CLIENT_INVALID_PORT,
    CLIENT_PASSWORD_REQUIRED,
    CLIENT_TOPOLOGY_DISCONNECTED,
    CLIENT_TOPOLOGY_POSITION_UNAVAILABLE,
    CLIENT_TOPOLOGY_REJECTED,
    CONFIGURED_NETWORK_FAILED,
    FIREWALL_ACTION_CANCELLED,
    FIREWALL_ACTION_FAILED,
    FIREWALL_START_CANCELLED,
    FIREWALL_START_FAILED,
    OK,
    PAIRING_IDENTITY_CLEAR_FAILED,
    REMOTE_VIEW_START_FAILED,
    ROLE_SWAP_FAILED,
    ROLE_SWAP_UNAVAILABLE,
    SERVER_DISPLAY_RESCAN_FAILED,
    SERVER_INVALID_PORT,
    SERVER_PASSWORD_REQUIRED,
    SERVER_START_FAILED,
    TOPOLOGY_DISCONNECTED,
    TOPOLOGY_LOCAL_APPLY_FAILED,
    format_error_code,
)
from app.preferences import UserPreferences
from app.ports import DEFAULT_BASE_PORT
from app.version import PRODUCT_NAME, PRODUCT_VERSION
from app.global_hotkey import GlobalHotkeyMonitor
from app.firewall import FirewallInspection, FirewallRuleSpec, FirewallState
from app.firewall_onboarding import (
    FirewallOnboarding,
    FirewallSetupOutcome,
    firewall_display,
)
from app.display_topology import DraftTopology, PlacedMachine
from app.topology_editor import CLIENT_COLORS, TopologyEditor
from app.topology_toast import (
    DisplayChangeWarningToast,
    TopologyIdentificationToast,
)
from app.windows_displays import (
    DisplayChangeMonitor,
    WindowsDisplayDiscovery,
    display_group_from_message,
)
from app.machine_identity import windows_machine_id
from app.startup import (
    acquire_running_marker,
    close_show_window_event,
    create_show_window_event,
    release_running_marker,
    start_installed_watcher_task,
)
from app.window_icon import (
    apply_win32_window_icons,
    apply_window_icon,
    set_process_app_user_model_id,
)

logger = logging.getLogger(__name__)

_LAZY_IMPORTS = {
    "ConduitServer": ("app.server", "ConduitServer"),
    "ConduitClient": ("app.client", "ConduitClient"),
    "certificate_fingerprint": ("app.crypto", "certificate_fingerprint"),
    "load_identity": ("app.crypto", "load_identity"),
    "pairing_code_from_fingerprint": ("app.crypto", "pairing_code_from_fingerprint"),
    "PeerTrustStore": ("app.trust", "PeerTrustStore"),
    "build_swap_layout_plan": ("app.role_swap", "build_swap_layout_plan"),
    "swap_layout_plan_to_message": ("app.role_swap", "swap_layout_plan_to_message"),
    "verify_swap_peer_trust": ("app.role_swap", "verify_swap_peer_trust"),
    "CandidateDecision": ("app.session", "CandidateDecision"),
    "PENDING_CLIENT_COLOR": ("app.session", "PENDING_CLIENT_COLOR"),
    "is_lan_ipv4": ("app.machine_network", "is_lan_ipv4"),
    "local_mac_for_ip": ("app.machine_network", "local_mac_for_ip"),
    "normalize_mac": ("app.machine_network", "normalize_mac"),
    "resolve_saved_machine_ip": ("app.machine_network", "resolve_saved_machine_ip"),
    "ConfiguredNetworkStore": ("app.configured_networks", "ConfiguredNetworkStore"),
    "COOLDOWN_AFTER_MANUAL_STOP_SECONDS": ("app.configured_networks", "COOLDOWN_AFTER_MANUAL_STOP_SECONDS"),
    "deserialize_topology_for_network": ("app.configured_networks", "deserialize_topology_for_network"),
    "serialize_topology_for_network": ("app.configured_networks", "serialize_topology_for_network"),
    "ConfiguredNetworkPresenceEngine": ("app.network_watcher", "ConfiguredNetworkPresenceEngine"),
    "discover_configured_network_server": ("app.network_watcher", "discover_configured_network_server"),
    "installed_startup": ("app.startup", "installed_startup"),
    "LayoutFlashOverlay": ("app.windows_map_overlay", "LayoutFlashOverlay"),
    "CursorSpinnerOverlay": ("app.windows_map_overlay", "CursorSpinnerOverlay"),
    "serialize_layout_flash_cells": ("app.remote_map", "serialize_layout_flash_cells"),
    "parse_layout_flash_cells": ("app.remote_map", "parse_layout_flash_cells"),
    "LAYOUT_FLASH_DURATION_MS": ("app.remote_map", "LAYOUT_FLASH_DURATION_MS"),
}


def __getattr__(name):
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = spec
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def _resolve(name):
    if name in globals():
        return globals()[name]
    return __getattr__(name)

def configure_main_window(window):
    if getattr(sys, "frozen", False) and Path(sys.executable).stem.casefold() == "conduit-keyboard-video":
        window.title(f"{PRODUCT_NAME} · Keyboard + Video Test")
    else:
        window.title(f"{PRODUCT_NAME} {PRODUCT_VERSION}")
    window.geometry("400x650")
    window.resizable(False, False)


def restore_saved_role(tabview, role):
    labels = {"server": "Server (Host)", "client": "Client"}
    label = labels.get(role)
    if label is not None:
        tabview.set(label)


def parse_port(value):
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65533 else None


def _build_saved_server_display_map(saved_servers, legacy_hosts=None):
    del legacy_hosts
    if not saved_servers:
        return [], {}
    name_counts = {}
    for entry in saved_servers:
        key = (entry.get("name") or entry.get("mac") or "").strip().casefold()
        if key:
            name_counts[key] = name_counts.get(key, 0) + 1
    labels = []
    mapping = {}
    for entry in saved_servers:
        base_name = (entry.get("name") or entry.get("mac") or "").strip()
        if not base_name:
            continue
        key = base_name.casefold()
        label = base_name
        if name_counts.get(key, 0) > 1 and entry.get("mac"):
            label = f"{base_name} ({entry['mac'][-5:]})"
        if label in mapping and entry.get("mac"):
            label = f"{base_name} ({entry['mac']})"
        labels.append(label)
        mapping[label] = dict(entry)
    return labels, mapping


def _displays_match_layout(expected_group, actual_group):
    expected_sig = tuple(
        (d.display_id, d.rect, d.dpi_percent, d.orientation, d.primary, d.enabled)
        for d in expected_group.displays
    )
    actual_sig = tuple(
        (d.display_id, d.rect, d.dpi_percent, d.orientation, d.primary, d.enabled)
        for d in actual_group.displays
    )
    return expected_sig == actual_sig


def save_role_safely(preferences, role):
    try:
        preferences.save_role(role)
        return True
    except Exception as error:
        logger.error("Could not save successful Conduit role (%s)", error_name(error))
        return False


import socket


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def write_status_message(widget, message, color="gray", white_text=None, show_ip=False):
    widget.configure(state="normal", text_color=color)
    widget.delete("1.0", "end")
    if show_ip:
        ip = get_local_ip()
        widget.insert("end", f"Server IP (IPv4): {ip}\n")
    if white_text and white_text in message:
        before, after = message.split(white_text, 1)
        widget.insert("end", before)
        widget.tag_config("pairing_code", foreground="white")
        widget.insert("end", white_text, "pairing_code")
        widget.insert("end", after)
    else:
        widget.insert("end", message)
    widget.configure(state="disabled")


def _firewall_scope_text(spec):
    message = (
        "Allow Conduit Server on local networks?\n\n"
        f"Windows will allow this Conduit executable to receive TCP "
        f"connections on ports {spec.tcp_ports} and UDP video streaming on "
        f"port {spec.udp_ports} from devices on your local subnet across "
        "Private, Domain, and Public networks. Internet traffic stays blocked.\n\n"
        "On shared Public Wi-Fi, use a Configured Network or a strong password. "
        "All handshakes are encrypted and repeated failed attempts trigger "
        "temporary IP blocking."
    )
    if spec.development_scope:
        message += (
            "\n\nThis development build runs through Python. Windows can "
            "restrict the rule to this Python executable, but not to the "
            "Conduit script alone. Packaged releases use a Conduit-specific "
            "rule."
        )
    return message


def _firewall_conflict_text(spec):
    message = (
        "Windows is blocking incoming Conduit connections.\n\n"
        "Repair will disable only the conflicting firewall rule for this "
        "exact executable, then verify Conduit's restricted rule.\n\n"
        f"Executable: {spec.executable_path}\n"
        f"TCP ports: {spec.tcp_ports}\n"
        f"UDP stream port: {spec.udp_ports}\n"
        "Scope: Private, Domain, and Public networks (LocalSubnet only). "
        "Internet traffic stays blocked."
    )
    if spec.development_scope:
        message += (
            "\n\nThis development build runs through Python. Disabling the "
            "conflicting rule affects this Python executable, which other "
            "Python applications may share. Packaged releases use a "
            "Conduit-specific executable."
        )
    return message


def ask_firewall_start_choice(
    parent,
    spec,
    *,
    configure_allowed=True,
    repair_required=False,
):
    """Show the explicit three-way Server start decision."""
    dialog = ctk.CTkToplevel(parent)
    apply_window_icon(dialog)
    install_keyboard_navigation(dialog)
    dialog.title("Conduit Firewall")
    tall_dialog = spec.development_scope or repair_required
    dialog.geometry("480x390" if tall_dialog else "430x270")
    dialog.resizable(False, False)
    dialog.transient(parent)
    result = {"value": "cancel"}

    ctk.CTkLabel(
        dialog,
        text=(
            _firewall_conflict_text(spec)
            if repair_required
            else _firewall_scope_text(spec)
        ),
        wraplength=440 if repair_required else 390,
        justify="left",
    ).pack(fill="x", padx=20, pady=(20, 14))

    def choose(value):
        result["value"] = value
        dialog.destroy()

    if repair_required:
        ctk.CTkButton(
            dialog,
            text="Repair and start",
            command=lambda: choose("repair"),
        ).pack(fill="x", padx=40, pady=4)
    elif configure_allowed:
        ctk.CTkButton(
            dialog,
            text="Configure and start",
            command=lambda: choose("configure"),
        ).pack(fill="x", padx=40, pady=4)
    if not repair_required:
        ctk.CTkButton(
            dialog,
            text="Start without setup",
            command=lambda: choose("without_setup"),
        ).pack(fill="x", padx=40, pady=4)
    ctk.CTkButton(
        dialog,
        text="Cancel",
        fg_color="gray",
        command=lambda: choose("cancel"),
    ).pack(fill="x", padx=40, pady=4)
    dialog.protocol("WM_DELETE_WINDOW", lambda: choose("cancel"))
    dialog.grab_set()
    dialog.wait_window()
    return result["value"]


import tkinter


class EntryUndoManager:
    def __init__(self, target_entry):
        self.target = target_entry
        try:
            self.history = [target_entry.get()]
        except Exception:
            self.history = [""]
        self.index = 0
        self._ignore = False

    def on_change(self, event=None):
        if self._ignore:
            return
        try:
            val = self.target.get()
        except Exception:
            return
        if self.history and self.history[self.index] == val:
            return
        self.history = self.history[:self.index + 1]
        self.history.append(val)
        self.index = len(self.history) - 1

    def undo(self, event=None):
        if self.index > 0:
            self.index -= 1
            self._apply()
        return "break"

    def redo(self, event=None):
        if self.index < len(self.history) - 1:
            self.index += 1
            self._apply()
        return "break"

    def _apply(self):
        self._ignore = True
        try:
            self.target.delete(0, 'end')
            self.target.insert(0, self.history[self.index])
        except Exception:
            pass
        finally:
            self._ignore = False


def enable_textbox_qol(widget):
    inner_entry = getattr(widget, '_entry', widget)
    if not hasattr(inner_entry, 'bind'):
        return None

    undo_mgr = EntryUndoManager(inner_entry)

    def _on_key_release(event):
        if event.keysym in ("Control_L", "Control_R", "Alt_L", "Alt_R", "Shift_L", "Shift_R"):
            return
        undo_mgr.on_change(event)

    def _select_all(event):
        try:
            inner_entry.select_range(0, 'end')
            inner_entry.icursor('end')
        except Exception:
            pass
        return "break"

    def _delete_word_left(event):
        try:
            cursor_pos = inner_entry.index('insert')
            text = inner_entry.get()
            if cursor_pos > 0:
                left_text = text[:cursor_pos].rstrip()
                space_idx = left_text.rfind(' ')
                new_pos = space_idx + 1 if space_idx != -1 else 0
                inner_entry.delete(new_pos, cursor_pos)
                undo_mgr.on_change()
        except Exception:
            pass
        return "break"

    def _delete_word_right(event):
        try:
            cursor_pos = inner_entry.index('insert')
            text = inner_entry.get()
            if cursor_pos < len(text):
                right_text = text[cursor_pos:].lstrip()
                space_idx = text.find(' ', cursor_pos + (len(text[cursor_pos:]) - len(right_text)))
                new_pos = space_idx if space_idx != -1 else len(text)
                inner_entry.delete(cursor_pos, new_pos)
                undo_mgr.on_change()
        except Exception:
            pass
        return "break"

    def _show_context_menu(event):
        menu = tkinter.Menu(inner_entry, tearoff=0)

        def _cut():
            try:
                inner_entry.event_generate("<<Cut>>")
                undo_mgr.on_change()
            except Exception:
                pass

        def _copy():
            try:
                inner_entry.event_generate("<<Copy>>")
            except Exception:
                pass

        def _paste():
            try:
                inner_entry.event_generate("<<Paste>>")
                undo_mgr.on_change()
            except Exception:
                pass

        def _select_all_menu():
            try:
                inner_entry.select_range(0, 'end')
                inner_entry.icursor('end')
            except Exception:
                pass

        menu.add_command(label="Undo", command=undo_mgr.undo)
        menu.add_command(label="Redo", command=undo_mgr.redo)
        menu.add_separator()
        menu.add_command(label="Cut", command=_cut)
        menu.add_command(label="Copy", command=_copy)
        menu.add_command(label="Paste", command=_paste)
        menu.add_separator()
        menu.add_command(label="Select All", command=_select_all_menu)

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    try:
        inner_entry.bind("<KeyRelease>", _on_key_release, add="+")
        inner_entry.bind("<Control-a>", _select_all, add="+")
        inner_entry.bind("<Control-A>", _select_all, add="+")
        inner_entry.bind("<Control-z>", undo_mgr.undo, add="+")
        inner_entry.bind("<Control-Z>", undo_mgr.redo, add="+")
        inner_entry.bind("<Control-y>", undo_mgr.redo, add="+")
        inner_entry.bind("<Control-Y>", undo_mgr.redo, add="+")
        inner_entry.bind("<Control-BackSpace>", _delete_word_left, add="+")
        inner_entry.bind("<Control-Delete>", _delete_word_right, add="+")
        inner_entry.bind("<Button-3>", _show_context_menu, add="+")
        inner_entry.bind("<Button-2>", _show_context_menu, add="+")
    except Exception as error:
        logger.debug("Could not attach textbox QoL bindings: %s", error_name(error))

    return undo_mgr


class ConduitGUI(ctk.CTk):
    def __init__(self):
        super().__init__()
        try:
            self._running_marker = acquire_running_marker()
        except Exception:
            self._running_marker = None
        
        apply_window_icon(self, is_root=True)
        configure_main_window(self)
        apply_win32_window_icons(self)
        self.after_idle(
            lambda: apply_win32_window_icons(self) if self.winfo_exists() else None
        )
        install_keyboard_navigation(self)
        
        self.server = None
        self.client = None
        self.preferences = UserPreferences()
        try:
            self.preferences.purge_legacy_ips()
        except Exception as error:
            logger.error("Could not clean legacy IP preferences (%s)", error_name(error))
        self.firewall_onboarding = FirewallOnboarding(
            scheduler=lambda callback: self.after(0, callback),
        )
        self._firewall_refresh_token = None
        self._firewall_start_warning = None
        saved_role = self.preferences.load_role()
        self.legacy_layout_position = self.preferences.load_client_position()
        self.known_hosts = []
        self._saved_server_display_map = {}
        self._client_auto_reconnect_target = None
        self._client_auto_reconnect_timer = None
        self._client_auto_reconnect_attempt = 0
        self._client_auto_reconnecting = False
        self._auto_restore_topology_snapshot = None
        self._auto_restore_machine_ids = set()
        self._auto_restore_warning_timer = None
        self._auto_restoring_topology = False
        self._configured_server_port = self.preferences.load_server_port()
        self._role_swap_in_progress = False
        self._awaiting_client_swap_prepare = False
        self._role_swap_token = None
        self._pending_role_swap_layout = None
        self._pending_role_swap_wait_timer = None
        self._pending_role_swap_client_retry_timer = None
        self._pending_client_swap_request_timer = None
        self._swap_auto_applying = False
        self._active_swap_client_target = None
        self._cn_store = None
        self._cn_presence_engine = None
        self._stop_cursor_spinner()
        self._cn_active_network_id = None
        self._cn_pending_topology = None
        self._cn_auto_applying = False
        self._cn_configure_in_progress = False
        self._cn_auto_connecting = False
        self._role_swap_cn_id = None
        self._layout_flash_overlay = None
        self._cn_auto_connect_target = None
        self._cn_auto_connect_timer = None
        self._cn_init_timer = None
        self.overlay_center_x = self.winfo_screenwidth() // 2
        self.overlay_center_y = self.winfo_screenheight() // 2
        self.overlay = None
        self.overlay_active = False
        self.remote_view = None
        self._is_reloading = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self._close_started = False
        self._intentional_disconnect_session_ids = set()
        self._expected_server_stop = False
        self._server_stopping = False
        self.transfer_toast = TransferToast(self, self._cancel_transfer)
        self._transfer_status_queue = queue.SimpleQueue()
        self.after(50, self._drain_transfer_status)
        self.topology_toast = TopologyIdentificationToast(
            self,
            on_disconnect=self.disconnect_client,
        )
        self.display_warning_toast = DisplayChangeWarningToast(self)
        self._server_display_monitor = None
        self.pairing_approval = PairingApprovalController(
            self,
            on_status=lambda message: self._set_status(
                message, "orange", error_code=OK
            ),
        )
        
        # UI setup
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        
        # Tabs for Mode Selection
        self.tabview = ctk.CTkTabview(self, command=self._on_tab_changed)
        self.tabview.grid(row=0, column=0, padx=20, pady=20, sticky="nsew")
        
        self.tab_server = self.tabview.add("Server (Host)")
        self.tab_client = self.tabview.add("Client")
        restore_saved_role(self.tabview, saved_role)

        # A machine may switch roles while testing or reconnecting. Keep one
        # in-memory password across both tabs so the hidden fields cannot drift
        # into two different credentials. The value is intentionally not
        # persisted by UserPreferences.
        self.shared_password = tkinter.StringVar(master=self)
        
        # Server UI
        saved_server_port = str(self.preferences.load_server_port())
        self.server_port_label = ctk.CTkLabel(self.tab_server, text="Port:")
        self.server_port_label.pack(pady=5)
        self.server_port_entry = ctk.CTkEntry(self.tab_server)
        self.server_port_entry.insert(0, saved_server_port)
        self.server_port_entry.pack(pady=5)
        enable_textbox_qol(self.server_port_entry)
        self.server_port_entry.bind(
            "<KeyRelease>",
            lambda event: self._on_server_port_edited(),
            add="+",
        )

        self.firewall_row = ctk.CTkFrame(
            self.tab_server,
            fg_color="transparent",
        )
        self.firewall_row.pack(fill="x", padx=12, pady=(0, 2))
        self.firewall_status_label = ctk.CTkLabel(
            self.firewall_row,
            text="Firewall: Checking...",
            anchor="w",
        )
        self.firewall_status_label.pack(side="left", expand=True, fill="x")
        self.firewall_action_btn = ctk.CTkButton(
            self.firewall_row,
            text="Configure",
            width=82,
            height=28,
            command=self._on_firewall_action,
        )
        
        self.server_password_label = ctk.CTkLabel(self.tab_server, text="Password:")
        self.server_password_label.pack(pady=2)
        self.server_password_entry = ctk.CTkEntry(
            self.tab_server,
            show="*",
            textvariable=self.shared_password,
        )
        self.server_password_entry.pack(pady=2)
        enable_textbox_qol(self.server_password_entry)
        
        saved_topology = self.preferences.load_active_topology()
        windows_name = socket.gethostname()
        server_machine_id = (
            saved_topology.server_id
            if saved_topology is not None
            else windows_machine_id()
        )
        try:
            server_group = WindowsDisplayDiscovery().discover(
                server_machine_id,
                windows_name,
            )
        except Exception as error:
            logger.error("Could not discover Server displays (%s)", error_name(error))
            if saved_topology is None:
                raise
            server_group = next(
                placed.group
                for placed in saved_topology.machines
                if placed.group.machine_id == saved_topology.server_id
            )
        if saved_topology is None:
            saved_topology = DraftTopology(
                server_id=server_machine_id,
                machines=(PlacedMachine(server_group, 0, 0),),
            ).validate().validated.activate(version=0)
        current_draft = DraftTopology(
            server_id=server_machine_id,
            machines=(PlacedMachine(server_group, 0, 0),),
        )
        self.topology_editor = TopologyEditor(
            self.tab_server,
            active=saved_topology,
            draft=current_draft,
            on_apply=self._on_topology_apply,
            on_cancel=self._on_topology_cancel,
            on_rescan=self._begin_topology_rescan,
        )
        self.topology_editor.pack(pady=8)
        
        self.server_action_row = ctk.CTkFrame(self.tab_server, fg_color="transparent")
        self.server_action_row.pack(pady=10)
        self.server_start_btn = ctk.CTkButton(self.server_action_row, text="Start Server", command=self.start_server)
        self.server_start_btn.pack(side="left", padx=4)
        self.server_stop_btn = ctk.CTkButton(self.server_action_row, text="Stop Server", width=100, fg_color="red", hover_color="darkred", command=self.stop_server)
        self.server_swap_btn = ctk.CTkButton(
            self.server_action_row,
            text="Swap",
            width=64,
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            command=self.swap_roles,
        )
        self.server_configure_btn = ctk.CTkButton(
            self.server_action_row,
            text="Configure Network",
            width=136,
            fg_color="#0F766E",
            hover_color="#115E59",
            command=self.configure_network,
        )
        self.remote_mode_var = tkinter.BooleanVar(value=False)
        self.remote_mode_toggle = ctk.CTkSwitch(
            self.tab_server, text='Remote Mode', variable=self.remote_mode_var,
            command=self._on_remote_mode_toggled,
        )
        self.remote_mode_toggle.pack(side='bottom', pady=12)
        
        # Client UI
        self.client_ip_label = ctk.CTkLabel(self.tab_client, text="Server (name, MAC, or IP):")
        self.client_ip_label.pack(pady=5)

        saved_servers = self.load_saved_servers()
        server_labels, self._saved_server_display_map = _build_saved_server_display_map(
            saved_servers,
        )
        if server_labels:
            default_ip = server_labels[0]
            ip_list = server_labels
            default_record = self._saved_server_display_map.get(default_ip)
        else:
            default_ip = ""
            ip_list = []
            default_record = None

        self.client_ip_entry = ctk.CTkComboBox(self.tab_client, values=ip_list, command=self.on_ip_select)
        self.client_ip_entry.set(default_ip)
        self.client_ip_entry.pack(pady=(5, 2))
        enable_textbox_qol(self.client_ip_entry)

        initial_mac_hint = (
            f"MAC: {default_record['mac']}"
            if default_record is not None and default_record.get("mac")
            else ""
        )
        self.client_resolved_ip_label = ctk.CTkLabel(
            self.tab_client,
            text=initial_mac_hint,
            text_color="#a0a0a0",
            font=("Segoe UI", 11),
            height=16,
        )
        self.client_resolved_ip_label.pack(pady=(0, 3))

        self.client_port_label = ctk.CTkLabel(self.tab_client, text="Port:")
        self.client_port_label.pack(pady=5)
        self.client_port_entry = ctk.CTkEntry(self.tab_client)
        if default_record is not None and default_record.get("port") is not None:
            default_port = str(default_record["port"])
        else:
            default_port = str(DEFAULT_BASE_PORT)
        self.client_port_entry.insert(0, default_port)
        self.client_port_entry.pack(pady=5)
        enable_textbox_qol(self.client_port_entry)
        
        self.client_password_label = ctk.CTkLabel(self.tab_client, text="Password:")
        self.client_password_label.pack(pady=5)
        self.client_password_entry = ctk.CTkEntry(
            self.tab_client,
            show="*",
            textvariable=self.shared_password,
        )
        self.client_password_entry.pack(pady=5)
        enable_textbox_qol(self.client_password_entry)
        
        self.client_action_row = ctk.CTkFrame(self.tab_client, fg_color="transparent")
        self.client_action_row.pack(pady=10)
        self.client_connect_btn = ctk.CTkButton(self.client_action_row, text="Connect", command=self.connect_client)
        self.client_connect_btn.pack(side="left", padx=4)
        self.client_disconnect_btn = ctk.CTkButton(self.client_action_row, text="Disconnect", width=100, fg_color="red", hover_color="darkred", command=self.disconnect_client)
        self.client_swap_btn = ctk.CTkButton(
            self.client_action_row,
            text="Swap",
            width=64,
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            command=self.swap_roles,
        )
        self.client_configure_btn = ctk.CTkButton(
            self.client_action_row,
            text="Configure Network",
            width=136,
            fg_color="#0F766E",
            hover_color="#115E59",
            command=self.configure_network,
        )

        self.repair_btn = ctk.CTkButton(
            self.tab_client, text="Forget saved identity and re-pair",
            command=self.clear_client_trust,
        )
        self.repair_btn.pack(pady=5)

        self.status_text = ctk.CTkTextbox(self, height=92, wrap="word")
        self.status_text._textbox.configure(takefocus=False)
        self.status_text.grid(row=1, column=0, padx=20, pady=(0, 14), sticky="nsew")
        self._set_status("Status: Idle", "gray", error_code=OK)
        
        # Global Hotkey Monitor
        self.global_hotkey_monitor = GlobalHotkeyMonitor(
            on_emergency_exit=self._on_emergency_exit_global,
            on_reload_connection=self._on_reload_connection_global,
            on_toggle_daemon=self.toggle_daemon_mode,
        )
        self.global_hotkey_monitor.start()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(0, self._refresh_firewall_status)
        from app.update_navigation import UpdateNavigation
        self.update_navigation = UpdateNavigation(
            self, self.tabview, on_close=self.on_close, status=self.status_text,
            on_available=self._on_update_available,
            on_activate_network=self._activate_configured_network,
            on_networks_changed=self._on_cn_networks_changed,
        )
        self.update_panel = self.update_navigation.panel
        self._prewarm_timer = self.after(250, self._start_runtime_prewarm)
        self._cn_init_timer = self.after(300, self._init_configured_networks)
        self._ensure_background_watcher()
        self._start_show_window_listener()

    def reveal_window(self):
        """Unhide and bring Conduit to the foreground when relaunched by the shortcut."""
        try:
            if self.state() in ("withdrawn", "iconic"):
                self.deiconify()
            self.lift()
            self._bring_window_to_front()
            self.focus_force()
            logger.info("[DAEMON] Conduit GUI revealed by launcher.")
        except Exception as error:
            logger.debug("Could not reveal Conduit window: %s", error_name(error))

    def _start_show_window_listener(self):
        if not getattr(sys, "frozen", False):
            return
        try:
            import win32event
        except Exception:
            return
        show_event = create_show_window_event()
        if show_event is None:
            return
        stop_event = win32event.CreateEvent(None, True, False, None)
        self._show_window_event = show_event
        self._show_window_stop = stop_event

        def _wait():
            handles = (stop_event, show_event)
            while not self.__dict__.get("_close_started", False):
                try:
                    rc = win32event.WaitForMultipleObjects(handles, False, win32event.INFINITE)
                except Exception:
                    return
                if rc == win32event.WAIT_OBJECT_0:
                    return
                if rc == win32event.WAIT_OBJECT_0 + 1:
                    try:
                        self.after(0, self.reveal_window)
                    except Exception:
                        return
                else:
                    return

        thread = threading.Thread(target=_wait, name="conduit-show-listener", daemon=True)
        self._show_window_thread = thread
        thread.start()

    def _stop_show_window_listener(self):
        stop_event = self.__dict__.pop("_show_window_stop", None)
        show_event = self.__dict__.pop("_show_window_event", None)
        thread = self.__dict__.pop("_show_window_thread", None)
        if stop_event is not None:
            try:
                import win32event

                win32event.SetEvent(stop_event)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        close_show_window_event(stop_event)
        close_show_window_event(show_event)

    def _ensure_background_watcher(self):
        """Keep the installed configured-network watcher alive whenever Conduit opens.

        The watcher yields while this window runs and takes over again as soon
        as Conduit closes, so peers can wake this PC without opening the app.
        """
        if not getattr(sys, "frozen", False):
            return

        def _start():
            try:
                if start_installed_watcher_task():
                    logger.info("Configured-network background watcher started.")
            except Exception as error:
                logger.warning("Could not start configured-network watcher (%s)", error_name(error))

        threading.Thread(target=_start, name="conduit-watcher-start", daemon=True).start()

    def _start_runtime_prewarm(self):
        self._prewarm_timer = None
        if self.__dict__.get("_close_started", False):
            return

        def _warm():
            for module_name in ("app.server", "app.client", "app.crypto"):
                if self.__dict__.get("_close_started", False):
                    return
                try:
                    importlib.import_module(module_name)
                except Exception as error:
                    logger.warning("Runtime prewarm failed for %s (%s)", module_name, error_name(error))
                    return

        threading.Thread(
            target=_warm,
            name="conduit-prewarm",
            daemon=True,
        ).start()

    def _cancel_prewarm_timer(self):
        timer = self.__dict__.pop("_prewarm_timer", None)
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass

    def destroy(self):
        self._cancel_prewarm_timer()
        self._cancel_after_timer("_cn_init_timer")
        self._stop_show_window_listener()
        self._stop_idle_cn_presence()
        self._stop_cursor_spinner()
        self._hide_layout_flash()
        super().destroy()

    def report_callback_exception(self, exc, val, tb):
        logger.error("Unhandled UI callback exception", exc_info=(exc, val, tb))
        if sys.stderr is not None:
            super().report_callback_exception(exc, val, tb)

    def _on_update_available(self, version, critical=None):
        from app.update_navigation import UPDATE_AVAILABLE_COLOR, UPDATE_CRITICAL_COLOR

        if critical is None:
            panel = self.__dict__.get("update_panel")
            update = getattr(panel, "update", None)
            critical = bool(getattr(update, "critical", False))
        color = UPDATE_CRITICAL_COLOR if critical else UPDATE_AVAILABLE_COLOR
        prefix = "Critical update: " if critical else ""
        self._set_status(
            f"{prefix}Conduit {version} is available. Open Settings to download it.",
            color,
            error_code=OK,
        )

    def load_known_hosts(self):
        return []

    def load_saved_servers(self):
        try:
            return self.preferences.load_saved_machines("server")
        except Exception as error:
            logger.error("Failed to load saved servers (%s)", error_name(error))
        return []

    def _set_client_resolved_ip_hint(self, text):
        label = self.__dict__.get("client_resolved_ip_label")
        if label is not None:
            label.configure(text=text)

    def _selected_saved_server_mac_hint(self):
        entry = self.__dict__.get("client_ip_entry")
        if entry is None:
            return ""
        choice = entry.get().strip()
        record = (self.__dict__.get("_saved_server_display_map") or {}).get(choice)
        if record is not None and record.get("mac"):
            return f"MAC: {record['mac']}"
        return ""

    def _refresh_saved_server_dropdown(self, *, selected_mac=None, live_ip=None):
        saved_servers = self.load_saved_servers()
        labels, display_map = _build_saved_server_display_map(saved_servers)
        self._saved_server_display_map = display_map
        if not labels:
            self._set_client_resolved_ip_hint(f"Connected IP: {live_ip}" if live_ip else "")
            return None
        chosen = labels[0]
        for label in labels:
            record = display_map[label]
            if selected_mac is not None and record.get("mac") == selected_mac:
                chosen = label
                break
        chosen_record = display_map.get(chosen)
        self.client_ip_entry.configure(values=labels)
        self.client_ip_entry.set(chosen)
        if chosen_record is not None and chosen_record.get("port") is not None:
            self.client_port_entry.delete(0, 'end')
            self.client_port_entry.insert(0, str(chosen_record["port"]))
        if live_ip:
            hint = f"Connected IP: {live_ip}"
        elif chosen_record is not None and chosen_record.get("mac"):
            hint = f"MAC: {chosen_record['mac']}"
        else:
            hint = ""
        self._set_client_resolved_ip_hint(hint)
        return chosen

    def on_ip_select(self, choice):
        display_map = self.__dict__.get("_saved_server_display_map") or {}
        record = display_map.get(choice)
        if record is not None:
            if record.get("port") is not None:
                self.client_port_entry.delete(0, 'end')
                self.client_port_entry.insert(0, str(record["port"]))
            hint = f"MAC: {record['mac']}" if record.get("mac") else ""
            self._set_client_resolved_ip_hint(hint)
            return
        self._set_client_resolved_ip_hint("")

    def _on_server_port_edited(self):
        parsed = parse_port(self.server_port_entry.get())
        if parsed is not None:
            self._configured_server_port = parsed
        self._schedule_firewall_refresh()

    def _schedule_firewall_refresh(self):
        token = self._firewall_refresh_token
        if token is not None:
            try:
                self.after_cancel(token)
            except Exception:
                pass
        self._firewall_refresh_token = self.after(
            250,
            self._refresh_firewall_status,
        )

    def _refresh_firewall_status(self):
        self._firewall_refresh_token = None
        port = parse_port(self.server_port_entry.get())
        if port is None:
            inspection = FirewallInspection(
                FirewallState.UNAVAILABLE,
                "invalid_port",
            )
        else:
            self.firewall_onboarding.refresh(port)
            inspection = self.firewall_onboarding.inspection
        self._render_firewall_inspection(inspection)

    def _render_firewall_inspection(self, inspection):
        display = firewall_display(inspection)
        self.firewall_status_label.configure(
            text=f"Firewall: {display.label}",
            text_color=display.color,
        )
        if display.action is None:
            self.firewall_action_btn.pack_forget()
        else:
            self.firewall_action_btn.configure(
                text=display.action,
                state="normal",
            )
            self.firewall_action_btn.pack(side="right")

    def _show_firewall_help(self):
        inspection = self.firewall_onboarding.inspection
        display = firewall_display(inspection)
        messagebox.showinfo("Conduit Firewall", display.explanation)

    def _on_firewall_action(self):
        port = parse_port(self.server_port_entry.get())
        if port is None:
            self._set_status(
                "Status: Invalid port\n"
                "Enter a base port from 1 to 65533.",
                "red",
                error_code=SERVER_INVALID_PORT,
            )
            return
        if self.firewall_onboarding.inspection.state not in {
            FirewallState.MISSING,
            FirewallState.STALE,
            FirewallState.CONFLICT,
        }:
            self._show_firewall_help()
            return
        spec = FirewallRuleSpec(self.firewall_onboarding.executable_path, port)
        conflict = (
            self.firewall_onboarding.inspection.state
            is FirewallState.CONFLICT
        )
        consent = messagebox.askyesno(
            "Repair Conduit Firewall"
            if conflict
            else "Configure Conduit Firewall",
            _firewall_conflict_text(spec)
            if conflict
            else _firewall_scope_text(spec),
        )
        def complete_setup(result):
            self._render_firewall_inspection(
                self.firewall_onboarding.inspection
            )
            if result.outcome is FirewallSetupOutcome.DECLINED:
                self._set_status(
                    "Status: Firewall setup was cancelled.",
                    "orange",
                    error_code=FIREWALL_ACTION_CANCELLED,
                )
            elif result.outcome is not FirewallSetupOutcome.READY:
                self._set_status(
                    "Status: Firewall setup did not complete.\n"
                    "Try again or ask your administrator for help.",
                    "red",
                    error_code=FIREWALL_ACTION_FAILED,
                )

        result = self.firewall_onboarding.configure_async(
            port,
            consent=lambda scope: consent,
            on_complete=complete_setup,
        )
        if result is None:
            self.firewall_action_btn.configure(state="disabled")
            self._set_status(
                "Status: Repairing Windows Firewall..."
                if conflict
                else "Status: Configuring Windows Firewall...",
                "orange",
                error_code=OK,
            )
        else:
            complete_setup(result)

    def start_server(self):
        self._stop_idle_cn_presence()
        self._stop_cursor_spinner()
        self._cn_active_network_id = None
        self._cn_pending_topology = None
        port = parse_port(self.server_port_entry.get())
        if port is None:
            self._set_status(
                "Status: Invalid port\nEnter a base port from 1 to 65533.",
                "red",
                error_code=SERVER_INVALID_PORT,
            )
            return
        password = self.server_password_entry.get()
        
        if not password:
            self._set_status(
                "Status: Error - Password required",
                "red",
                error_code=SERVER_PASSWORD_REQUIRED,
            )
            return
        self._configured_server_port = port

        onboarding = self.__dict__.get("firewall_onboarding")
        if onboarding is None:
            self._start_server_after_firewall(port, password)
            return
        if onboarding.busy:
            return

        onboarding.refresh(port)
        if hasattr(self, "_render_firewall_inspection"):
            self._render_firewall_inspection(onboarding.inspection)
        if onboarding.inspection.state in {
            FirewallState.READY,
            FirewallState.DEVELOPMENT,
            FirewallState.PUBLIC_ONLY,
        }:
            if onboarding.inspection.state is FirewallState.DEVELOPMENT:
                self._firewall_start_warning = (
                    "Development firewall rule targets Python."
                )
            elif onboarding.inspection.state is FirewallState.PUBLIC_ONLY:
                self._firewall_start_warning = (
                    "Public Wi-Fi detected: use a Configured Network or strong password on shared networks."
                )
            else:
                self._firewall_start_warning = None
            self._start_server_after_firewall(port, password)
            return

        spec = FirewallRuleSpec(onboarding.executable_path, port)
        configure_allowed = onboarding.inspection.state in {
            FirewallState.MISSING,
            FirewallState.STALE,
        }
        repair_required = (
            onboarding.inspection.state is FirewallState.CONFLICT
        )
        choice = ask_firewall_start_choice(
            self,
            spec,
            configure_allowed=configure_allowed,
            repair_required=repair_required,
        )
        if choice in {"configure", "repair"}:
            self._firewall_start_warning = None

            def start_after_setup():
                if (
                    onboarding.inspection.state
                    is FirewallState.DEVELOPMENT
                ):
                    self._firewall_start_warning = (
                        "Development firewall rule targets Python."
                    )
                elif (
                    onboarding.inspection.state
                    is FirewallState.PUBLIC_ONLY
                ):
                    self._firewall_start_warning = (
                        "Public Wi-Fi detected: use a Configured Network or strong password on shared networks."
                    )
                self._start_server_after_firewall(port, password)

            def complete_setup(result):
                self.server_start_btn.configure(state="normal")
                self._render_firewall_inspection(onboarding.inspection)
                if result.outcome is FirewallSetupOutcome.DECLINED:
                    self._set_status(
                        "Status: Firewall setup was cancelled. Server not started.",
                        "orange",
                        error_code=FIREWALL_START_CANCELLED,
                    )
                elif result.outcome is not FirewallSetupOutcome.READY:
                    self._set_status(
                        "Status: Firewall setup did not complete. Server not "
                        "started.\nTry again or ask your administrator for help.",
                        "red",
                        error_code=FIREWALL_START_FAILED,
                    )

            result = onboarding.configure_async(
                port,
                consent=lambda scope: True,
                on_ready=start_after_setup,
                on_complete=complete_setup,
            )
            if result is None:
                self.server_start_btn.configure(state="disabled")
                self._set_status(
                    "Status: Repairing Windows Firewall..."
                    if choice == "repair"
                    else "Status: Configuring Windows Firewall...",
                    "orange",
                    error_code=OK,
                )
            else:
                complete_setup(result)
        elif choice == "without_setup":
            self._firewall_start_warning = (
                "Firewall setup was skipped; remote connections may be blocked."
            )
            self._start_server_after_firewall(port, password)

    def _start_server_after_firewall(
        self,
        port,
        password,
        *,
        role_swap_token=None,
        bind_retry_deadline=None,
        allow_password_auth=True,
        configured_network_id=None,
    ):
        self._stop_idle_cn_presence()
        if (
            role_swap_token is not None
            and self.__dict__.get("_role_swap_token") != role_swap_token
        ):
            return
        self._configured_server_port = port
        self._close_remote_view()
        if self.server:
            self._stop_server_display_monitor()
            self.server.stop()

        editor = self.__dict__.get("topology_editor")
        if editor is not None:
            self._set_topology_action_mode("apply")
            try:
                server_id = editor.state.active.server_id
                server_group = WindowsDisplayDiscovery().discover(
                    server_id,
                    socket.gethostname(),
                )
            except Exception as error:
                logger.error(
                    "Could not rebuild the Server display anchor (%s)",
                    error_name(error),
                )
                server_group = next(
                    placed.group
                    for placed in editor.state.active.machines
                    if placed.group.machine_id == editor.state.active.server_id
                )
            editor.state.reconcile_draft(server_group, ())
            editor._render()
            
        if not self.overlay:
            self._init_overlay()
            
        server_kwargs = dict(
            password=password,
            port=port,
            on_capture_start=self.show_overlay,
            on_capture_stop=self.hide_overlay,
            on_transfer_status=self._on_transfer_status,
            on_app_shutdown=self._on_emergency_exit_global,
            on_topology_edit_cancel=lambda: self.after(
                0,
                self.topology_editor.cancel_edits,
            ),
        )
        if configured_network_id is None:
            try:
                store = self._get_cn_store()
                local_id = windows_machine_id()
                for net in store.load_networks():
                    if net.auto_connect and net.port == port and net.local_role(local_id) == "server":
                        store.clear_manual_disconnect(net.network_id)
            except Exception:
                pass
        if not allow_password_auth or configured_network_id is not None:
            server_kwargs["allow_password_auth"] = allow_password_auth
            server_kwargs["configured_network_store"] = self._get_cn_store()
            server_kwargs["configured_network_id"] = configured_network_id
        self.server = _resolve("ConduitServer")(**server_kwargs)
        self.server.on_peer_ip_blocked = (
            lambda ip, _reason, source=self.server: self.after(
                0,
                lambda: self._on_peer_ip_blocked(source, ip),
            )
        )
        self.server.on_configured_network_request = (
            lambda session_id, network_name=None, source=self.server: self.after(
                0,
                lambda: self._on_server_configured_network_request(source, session_id, network_name),
            )
        )
        self.server.on_role_swap_availability_changed = (
            lambda _avail, source=self.server: self.after(
                0,
                lambda: self._on_server_swap_availability_changed(source),
            )
        )
        self.server.on_role_swap_requested = (
            lambda session_id, source=self.server: self.after(
                0,
                lambda: self._on_server_role_swap_requested(source, session_id),
            )
        )
        self.server.control_network.register_callback('connected', self._on_server_client_connected)
        self.server.on_reload_started = lambda source=self.server: self.after(
            0, lambda: self._begin_reload_layout_restore(source)
        )
        self.server.control_network.register_callback('disconnected', self._on_server_client_disconnected)
        self.server.control_network.register_callback('set_daemon_mode', self._on_remote_daemon_mode)
        self.server.control_network.register_callback('disconnect_notice', self._on_disconnect_notice)
        self.server.control_network.register_callback('reload_connection', self._on_remote_reload_connection)
        self.server.control_network.register_callback('shutdown_app', self._on_remote_app_shutdown)
        self.server.control_network.register_callback(
            'candidate_pending',
            lambda data, source=self.server: self._on_server_candidate_pending(
                source,
                data,
            ),
        )
        self.server.control_network.register_callback(
            'display_inventory',
            lambda data, source=self.server: self._on_server_display_inventory(
                source,
                data,
            ),
        )
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        self.server.set_screen_size(screen_width, screen_height)
        remote_choice = self.__dict__.get('remote_mode_var')
        remote_enabled = remote_choice is not None and bool(remote_choice.get())
        if remote_enabled:
            primary = self._server_primary_rect()
            self.server.remote_viewport = (primary.right - primary.left, primary.bottom - primary.top)
        else:
            self.server.remote_viewport = None
        
        if self.server.start():
            activate_topology = getattr(
                self.server,
                'activate_client_topology',
                None,
            )
            if activate_topology is not None:
                start_result = self.topology_editor.state.draft.validate()
                if start_result.is_valid:
                    activate_topology(
                        start_result.validated.activate(
                            self.topology_editor.state.active.version
                        )
                    )
            save_role_safely(self.preferences, "server")
            try:
                self.preferences.save_server_port(port)
            except Exception as error:
                logger.error("Could not save server port (%s)", error_name(error))
            fingerprint = _resolve("certificate_fingerprint")(self.server.identity.cert_path)
            code = _resolve("pairing_code_from_fingerprint")(fingerprint)
            recovery = (
                "\nA damaged identity was replaced; existing clients must re-pair."
                if self.server.identity.recovered else ""
            )
            if (
                role_swap_token is not None
                and self.__dict__.get("_role_swap_token") == role_swap_token
            ):
                pending_swap = self.__dict__.get("_pending_role_swap_layout") or {}
                peer_label = pending_swap.get("expected_client_name") or "peer"
                self._set_status(
                    f"Status: Swapped to Server on port {port}. Waiting for {peer_label} to reconnect...",
                    "orange",
                    error_code=OK,
                )
                self._cancel_after_timer("_pending_role_swap_wait_timer")
                self._pending_role_swap_wait_timer = self.after(
                    15000,
                    lambda t=role_swap_token: self._expire_server_swap_wait(t),
                )
            elif configured_network_id is not None and not allow_password_auth:
                warning_suffix = (
                    f"\nWarning: {self._firewall_start_warning}"
                    if self.__dict__.get("_firewall_start_warning")
                    else ""
                )
                self._set_status(
                    f"Status: Configured network listening on port {port} "
                    f"(key-verified peers only){warning_suffix}",
                    "orange" if self.__dict__.get("_firewall_start_warning") else "green",
                    error_code=OK,
                )
            else:
                self._set_status(
                    f"Status: Server listening on port {port}\n"
                    f"Pairing code: {code}{recovery}"
                    + (
                        f"\nWarning: {self._firewall_start_warning}"
                        if self.__dict__.get("_firewall_start_warning")
                        else ""
                    ),
                    (
                        "orange"
                        if self.server.identity.recovered
                        or self.__dict__.get("_firewall_start_warning")
                        else "green"
                    ),
                    white_text=code,
                    error_code=OK,
                )
            self.server_start_btn.pack_forget()
            self.server_stop_btn.pack(side="left", padx=4)
            self._update_swap_buttons()
            self._start_server_display_monitor(self.server)
            if remote_enabled:
                try:
                    from app.remote_view import RemoteView
                    self.remote_view = RemoteView(self, self.server, primary)
                except Exception as error:
                    logger.error('Could not start remote viewer (%s)', error_name(error))
                    self.stop_server()
                    self._set_status(
                        'Status: Remote viewer could not start. Server stopped.',
                        'red',
                        error_code=REMOTE_VIEW_START_FAILED,
                    )
        else:
            if (
                role_swap_token is not None
                and self.__dict__.get("_role_swap_token") == role_swap_token
            ):
                if bind_retry_deadline is not None and time.monotonic() < bind_retry_deadline:
                    self._cancel_after_timer("_pending_role_swap_wait_timer")
                    self._pending_role_swap_wait_timer = self.after(
                        100,
                        lambda: self._start_server_after_firewall(
                            port,
                            password,
                            role_swap_token=role_swap_token,
                            bind_retry_deadline=bind_retry_deadline,
                        ),
                    )
                    return
                self.server = None
                self._cancel_role_swap()
                self._set_status(
                    f"Status: Role swap failed — could not start Server on port {port}.",
                    "red",
                    error_code=ROLE_SWAP_FAILED,
                )
                self.ensure_visible()
                return
            self.server = None
            self._set_status(
                "Status: Could not start server\n"
                "Close any other Conduit server (including the installed app), "
                "or choose a different port.",
                "red",
                error_code=SERVER_START_FAILED,
            )
            self._start_idle_cn_presence(
                send_initial_burst=False,
                reason="server_start_failed",
            )

    def _cancel_client_auto_reconnect(self):
        timer = self.__dict__.get("_client_auto_reconnect_timer")
        self._client_auto_reconnect_timer = None
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass
        self._client_auto_reconnect_target = None
        self._client_auto_reconnect_attempt = 0
        self._client_auto_reconnecting = False

    def _schedule_client_auto_reconnect(self):
        if self.__dict__.get("_close_started", False):
            return
        target = self.__dict__.get("_client_auto_reconnect_target")
        if target is None:
            return
        existing = self.__dict__.get("_client_auto_reconnect_timer")
        if existing is not None:
            try:
                self.after_cancel(existing)
            except Exception:
                pass
            self._client_auto_reconnect_timer = None
        attempt = self.__dict__.get("_client_auto_reconnect_attempt", 0)
        delays_ms = (1000, 2000, 3000, 5000)
        delay = delays_ms[min(attempt, len(delays_ms) - 1)]
        self._client_auto_reconnect_attempt = attempt + 1
        self._client_auto_reconnecting = True
        self._client_auto_reconnect_timer = self.after(delay, self._attempt_client_auto_reconnect)

    def _attempt_client_auto_reconnect(self):
        self._client_auto_reconnect_timer = None
        if (
            self.__dict__.get("_close_started", False)
            or not self.__dict__.get("_client_auto_reconnecting", False)
        ):
            return
        target = self.__dict__.get("_client_auto_reconnect_target")
        if target is None:
            self._client_auto_reconnecting = False
            return
        if target.get("configured_network_id"):
            network = self._get_cn_store().find_network(target["configured_network_id"])
            if network is None:
                self._cancel_client_auto_reconnect()
                return
            server_member = network.server_member()
            saved_record = (
                {
                    "role": "server",
                    "mac": server_member.mac,
                    "name": server_member.windows_name,
                    "port": network.port,
                    "machine_id": server_member.machine_id,
                }
                if (server_member.mac or server_member.machine_id)
                else None
            )
            self._start_client_connection(
                target_text=server_member.windows_name or target.get("name") or network.name,
                port=network.port,
                password="",
                saved_record=saved_record,
                configured_network=network,
                auto_reconnect=True,
            )
            return
        saved_record = None
        if target.get("mac") or target.get("machine_id"):
            saved_record = {
                "role": "server",
                "mac": target.get("mac"),
                "name": target.get("name"),
                "port": target.get("port"),
                "machine_id": target.get("machine_id"),
            }
            target_text = target.get("name") or target.get("mac") or ""
        elif target.get("manual_ip"):
            target_text = target["manual_ip"]
        else:
            self._cancel_client_auto_reconnect()
            return
        self._start_client_connection(
            target_text=target_text,
            port=target["port"],
            password=target["password"],
            saved_record=saved_record,
            auto_reconnect=True,
        )

    def _clear_auto_restore_topology(self):
        timer = self.__dict__.get("_auto_restore_warning_timer")
        self._auto_restore_warning_timer = None
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass
        self._auto_restore_topology_snapshot = None
        ids = self.__dict__.get("_auto_restore_machine_ids")
        if ids is not None:
            ids.clear()
        self._auto_restoring_topology = False

    def connect_client(self):
        self._stop_idle_cn_presence()
        self._cancel_cn_auto_connect()
        self._cancel_client_auto_reconnect()
        self._stop_cursor_spinner()
        self._cn_active_network_id = None
        target_text = self.client_ip_entry.get().strip()
        port = parse_port(self.client_port_entry.get())
        if port is None:
            self._set_status(
                "Status: Invalid port\nEnter a base port from 1 to 65533.",
                "red",
                error_code=CLIENT_INVALID_PORT,
            )
            return
        password = self.client_password_entry.get()
        
        if not password:
            self._set_status(
                "Status: Error - Password required",
                "red",
                error_code=CLIENT_PASSWORD_REQUIRED,
            )
            return

        display_map = self.__dict__.get("_saved_server_display_map") or {}
        saved_record = None
        if target_text in display_map and display_map[target_text].get("mac"):
            saved_record = dict(display_map[target_text])
        else:
            prefs = self.__dict__.get("preferences")
            if target_text and prefs is not None and hasattr(prefs, "find_saved_machine"):
                saved_record = (
                    prefs.find_saved_machine("server", name=target_text)
                    or prefs.find_saved_machine("server", mac=target_text)
                )
        if saved_record is None and not target_text:
            self._set_status(
                "Status: Enter the Server IP address, name, or MAC address.",
                "red",
                error_code=CLIENT_CONNECTION_FAILED,
            )
            return
        if saved_record is None:
            direct_mac = _resolve("normalize_mac")(target_text)
            if direct_mac is not None:
                saved_record = {
                    "role": "server",
                    "mac": direct_mac,
                    "name": None,
                    "port": port,
                    "machine_id": None,
                }
        self._start_client_connection(
            target_text=target_text,
            port=port,
            password=password,
            saved_record=saved_record,
            auto_reconnect=False,
        )

    def _start_client_connection(
        self,
        *,
        target_text,
        port,
        password,
        saved_record=None,
        auto_reconnect=False,
        direct_ip=None,
        preapproved_fingerprint=None,
        role_swap_connect=False,
        configured_network=None,
    ):
        self._stop_idle_cn_presence()
        expected_mac = saved_record.get("mac") if saved_record else None
        if configured_network is not None and expected_mac is None:
            expected_mac = configured_network.server_member().mac

        previous_client = self.__dict__.get("client")
        self.client = None
        if previous_client is not None:
            try:
                previous_client.disconnect()
            except Exception:
                pass
            
        client_kwargs = dict(
            password=password,
            on_transfer_status=self._on_transfer_status,
            fingerprint_approval=self._approve_fingerprint,
            on_app_shutdown=self._on_emergency_exit_global,
            expected_mac=expected_mac,
            preapproved_fingerprint=preapproved_fingerprint,
        )
        if configured_network is not None:
            client_kwargs["configured_network"] = configured_network
            client_kwargs["configured_network_store"] = self._get_cn_store()
        client = _resolve("ConduitClient")(**client_kwargs)
        self.client = client
        client.on_configured_network_enrolled = (
            lambda net, source=client: self.after(
                0,
                lambda: self._on_client_configured_network_enrolled(source, net),
            )
        )
        client.on_configured_network_rejected = (
            lambda reason, source=client: self.after(
                0,
                lambda: self._on_client_configured_network_rejected(source, reason),
            )
        )
        client.on_reload_callback = lambda: self.after(0, self.reconnect_client)
        client.on_role_swap_availability_changed = (
            lambda _avail, source=client: self.after(
                0,
                lambda: self._on_client_swap_availability_changed(source),
            )
        )
        client.on_role_swap_prepare = (
            lambda prepared, source=client: self._handle_client_role_swap_prepare(
                source, prepared
            )
        )
        client.on_role_swap_commit = (
            lambda pending, source=client: self.after(
                0,
                lambda: self._execute_client_to_server_swap(source, pending),
            )
        )
        client.on_role_swap_aborted = (
            lambda reason, source=client: self.after(
                0,
                lambda: self._on_client_role_swap_aborted(source, reason),
            )
        )
        client.on_role_swap_rejected = (
            lambda reason, source=client: self.after(
                0,
                lambda: self._on_client_role_swap_rejected(source, reason),
            )
        )
        client.control_network.register_callback(
            'disconnected',
            lambda data, source=client: self._on_client_disconnected_event(source, data),
        )
        client.control_network.register_callback('set_daemon_mode', self._on_remote_daemon_mode)
        client.control_network.register_callback('disconnect_notice', self._on_disconnect_notice)
        client.control_network.register_callback('reload_connection', self._on_remote_reload_connection)
        client.control_network.register_callback('shutdown_app', self._on_remote_app_shutdown)
        client.control_network.register_callback(
            'topology_identify',
            lambda data, source=client: self._on_topology_identify(source, data),
        )
        client.control_network.register_callback(
            'candidate_pending',
            lambda data, source=client: self._on_candidate_pending_toast(
                source,
                data,
            ),
        )
        client.control_network.register_callback(
            'candidate_closed',
            lambda data, source=client: self._hide_topology_toast(source),
        )
        client.control_network.register_callback(
            'topology_applied',
            lambda data, source=client: self._on_client_topology_applied(source, data),
        )
        client.control_network.register_callback(
            'topology_cancelled',
            lambda data, source=client: self._hide_topology_toast(source),
        )
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        client.set_screen_size(screen_width, screen_height)
        if auto_reconnect or role_swap_connect:
            self.client_connect_btn.pack_forget()
            self.client_disconnect_btn.pack(side="left", padx=4)
            self._update_swap_buttons()
        else:
            self.client_connect_btn.configure(state="disabled")

        def start_connect(target_ip):
            def _on_connect_result(success, error_msg):
                # This is called from a background thread, use after() to update GUI safely
                self.after(
                    0,
                    lambda: self._handle_connect_result(
                        client, success, error_msg, target_ip, port
                    ),
                )
            client.connect(target_ip, port, _on_connect_result)

        if direct_ip:
            if not role_swap_connect:
                self._set_status(
                    f"Status: Connecting to {target_text or direct_ip}...",
                    "orange",
                    error_code=OK,
                )
            start_connect(direct_ip)
            return

        if configured_network is not None or (
            saved_record is not None and (saved_record.get("mac") or saved_record.get("machine_id"))
        ):
            record_for_resolve = dict(saved_record) if saved_record is not None else None
            if record_for_resolve is not None:
                record_for_resolve["port"] = port
            label_name = (
                (record_for_resolve.get("name") or record_for_resolve.get("mac"))
                if record_for_resolve is not None
                else None
            ) or (configured_network.name if configured_network is not None else None) or target_text
            mac_text = record_for_resolve.get("mac") if record_for_resolve is not None else None
            self._set_client_resolved_ip_hint(f"MAC: {mac_text}" if mac_text else "")
            if not role_swap_connect and (not auto_reconnect or self.__dict__.get("_client_auto_reconnect_attempt", 0) >= 3):
                prefix = "Reconnecting to" if auto_reconnect else "Locating"
                self._set_status(
                    f"Status: {prefix} {label_name}...",
                    "orange",
                    error_code=OK,
                )

            def resolve_and_connect():
                resolved_ip = None
                if configured_network is not None:
                    try:
                        resolved_ip, _peer_ready = _resolve("discover_configured_network_server")(
                            self._get_cn_store(),
                            configured_network,
                            windows_machine_id(),
                        )
                    except Exception:
                        resolved_ip = None
                    if resolved_ip is not None:
                        cn_target = self.__dict__.get("_cn_auto_connect_target")
                        if isinstance(cn_target, dict) and cn_target.get("network") is configured_network:
                            cn_target["peer_ip"] = resolved_ip
                if (
                    resolved_ip is None
                    and record_for_resolve is not None
                    and (record_for_resolve.get("mac") or record_for_resolve.get("machine_id"))
                ):
                    resolved_ip, _method = _resolve("resolve_saved_machine_ip")(record_for_resolve)

                def on_resolved():
                    if self.client is not client or self.__dict__.get("_close_started", False):
                        return
                    if resolved_ip is None:
                        self.client = None
                        try:
                            client.disconnect()
                        except Exception:
                            pass
                        self.client = client
                        self._handle_connect_result(
                            client,
                            False,
                            (
                                f"Could not find {label_name} on the local network. "
                                "Make sure Conduit Server is running on the same network, "
                                "or enter its current IP once."
                            ),
                            target_text,
                            port,
                        )
                        return
                    if not role_swap_connect and (not auto_reconnect or self.__dict__.get("_client_auto_reconnect_attempt", 0) >= 3):
                        self._set_status(
                            f"Status: Connecting to {label_name}...",
                            "orange",
                            error_code=OK,
                        )
                    start_connect(resolved_ip)

                self.after(0, on_resolved)

            threading.Thread(
                target=resolve_and_connect,
                name="conduit-resolve-server",
                daemon=True,
            ).start()
            return

        self._set_client_resolved_ip_hint("")
        if not auto_reconnect and not role_swap_connect:
            self._set_status(
                f"Status: Connecting to {target_text}:{port}...",
                "orange",
                error_code=OK,
            )
        start_connect(target_text)

    def _handle_connect_result(self, source, success, error_msg, ip, port):
        if self.client is not source:
            return
        self.client_connect_btn.configure(state="normal")
        self._is_reloading = False
        if success:
            self._stop_cursor_spinner()
            swap_target = self.__dict__.get("_active_swap_client_target")
            cn_target = self.__dict__.get("_cn_auto_connect_target")
            if cn_target is not None:
                self._cancel_cn_auto_connect()
            self._client_auto_reconnect_attempt = 0
            self._client_auto_reconnecting = False
            timer = self.__dict__.get("_client_auto_reconnect_timer")
            self._client_auto_reconnect_timer = None
            if timer is not None:
                try:
                    self.after_cancel(timer)
                except Exception:
                    pass
            save_role_safely(self.preferences, "client")
            control = getattr(source, "control_network", None)
            info = (getattr(control, "session_info", None) or {}) if control is not None else {}
            connected_ip = info.get("server_ip") or ip
            server_name = info.get("server_windows_name")
            server_mac = info.get("server_mac_address")
            server_machine_id = info.get("server_machine_id")
            server_fp = info.get("server_fingerprint")
            saved_pw = getattr(source, "password", "")
            if not saved_pw and "client_password_entry" in self.__dict__:
                try:
                    saved_pw = self.client_password_entry.get()
                except Exception:
                    saved_pw = ""
            self._client_auto_reconnect_target = {
                "mac": server_mac,
                "name": server_name or server_mac or connected_ip,
                "port": port,
                "machine_id": server_machine_id,
                "password": saved_pw,
                "manual_ip": None if (server_mac or server_machine_id) else connected_ip,
                "configured_network_id": info.get("network_id") or (
                    source.configured_network.network_id
                    if getattr(source, "configured_network", None) is not None
                    else None
                ),
            }
            if info.get("network_id"):
                self._cn_active_network_id = info.get("network_id")
            elif getattr(source, "configured_network", None) is not None:
                self._cn_active_network_id = source.configured_network.network_id

            if server_mac:
                saved = None
                try:
                    saved = self.preferences.save_machine(
                        "server",
                        mac=server_mac,
                        name=server_name or server_mac,
                        port=port,
                        machine_id=server_machine_id,
                        fingerprint=server_fp,
                    )
                except Exception as error:
                    logger.error("Failed to save server machine (%s)", error_name(error))
                self._refresh_saved_server_dropdown(
                    selected_mac=(saved or {}).get("mac") or server_mac,
                    live_ip=connected_ip,
                )
                shown_name = (saved or {}).get("name") or server_name or server_mac
                self._set_client_resolved_ip_hint(f"Connected IP: {connected_ip}")
                status_prefix = "Status: Roles swapped — connected to" if swap_target is not None else "Status: Connected to"
                self._set_status(
                    f"{status_prefix} {shown_name} ({connected_ip}:{port})",
                    "green",
                    error_code=OK,
                )
            else:
                if "client_resolved_ip_label" in self.__dict__:
                    self._set_client_resolved_ip_hint(f"Connected IP: {connected_ip}")
                label = f"{server_name} ({connected_ip}:{port})" if server_name else f"{connected_ip}:{port}"
                status_prefix = "Status: Roles swapped — connected to" if swap_target is not None else "Status: Connected to"
                self._set_status(
                    f"{status_prefix} {label}",
                    "green",
                    error_code=OK,
                )
            self.client_connect_btn.pack_forget()
            self.client_disconnect_btn.pack(side="left", padx=4)
            if swap_target is not None:
                self._cancel_role_swap()
            else:
                self._update_swap_buttons()
        else:
            toast = self.__dict__.get("topology_toast")
            if toast is not None:
                toast.hide()
            swap_target = self.__dict__.get("_active_swap_client_target")
            if (
                swap_target is not None
                and not self.__dict__.get("_close_started", False)
            ):
                from app.network import (
                    IncorrectPassword,
                    PairingDeclined,
                    PairingRequired,
                    PeerIdentityChanged,
                    ServerAtCapacity,
                )

                control = getattr(source, "control_network", None)
                last_error = getattr(control, "last_error", None)
                is_fatal = isinstance(
                    last_error,
                    (
                        IncorrectPassword,
                        PairingDeclined,
                        PairingRequired,
                        PeerIdentityChanged,
                        ServerAtCapacity,
                    ),
                )
                if not is_fatal and time.monotonic() < swap_target["deadline"]:
                    if self.client is source:
                        self.client = None
                    delays_ms = (150, 300, 500, 750, 1000, 1500)
                    delay = delays_ms[min(max(0, swap_target["attempt"] - 1), len(delays_ms) - 1)]
                    self._cancel_after_timer("_pending_role_swap_client_retry_timer")
                    self._pending_role_swap_client_retry_timer = self.after(
                        delay,
                        lambda t=swap_target["token"]: self._attempt_swap_client_connect(t),
                    )
                    return
                self._cancel_role_swap()
                self.client_disconnect_btn.pack_forget()
                self.client_connect_btn.pack(side="left", padx=4)
                self.ensure_visible()
                self._set_status(
                    f"Status: Role swap failed\n{error_msg}",
                    "red",
                    error_code=ROLE_SWAP_FAILED,
                    client_name=getattr(source, "windows_name", None),
                    client_specific=True,
                )
                return
            if (
                cn_auto_target := self.__dict__.get("_cn_auto_connect_target")
            ) is not None and not self.__dict__.get("_close_started", False):
                from app.network import (
                    IncorrectPassword,
                    PairingDeclined,
                    PairingRequired,
                    PeerIdentityChanged,
                    ServerAtCapacity,
                )

                control = getattr(source, "control_network", None)
                last_error = getattr(control, "last_error", None)
                is_fatal = isinstance(
                    last_error,
                    (
                        IncorrectPassword,
                        PairingDeclined,
                        PairingRequired,
                        PeerIdentityChanged,
                        ServerAtCapacity,
                    ),
                )
                if not is_fatal and time.monotonic() < cn_auto_target["deadline"]:
                    if self.client is source:
                        self.client = None
                    delays_ms = (250, 500, 750, 1000, 1500)
                    delay = delays_ms[min(max(0, cn_auto_target["attempt"] - 1), len(delays_ms) - 1)]
                    self._cancel_after_timer("_cn_auto_connect_timer")
                    self._cn_auto_connect_timer = self.after(
                        delay,
                        self._attempt_cn_auto_connect,
                    )
                    return
                self._cancel_cn_auto_connect()
                self._cn_auto_connecting = False
                self._stop_cursor_spinner()
                if self.client is source:
                    self.client = None
                try:
                    source.disconnect()
                except Exception:
                    pass
                self.client_disconnect_btn.pack_forget()
                self.client_connect_btn.pack(side="left", padx=4)
                self._update_swap_buttons()
                self.ensure_visible()
                self._set_status(
                    f"Status: Configured network connection failed\n{error_msg}",
                    "red",
                    error_code=CONFIGURED_NETWORK_FAILED,
                )
                self._start_idle_cn_presence(
                    send_initial_burst=False,
                    reason="cn_connect_failed",
                )
                return
            if (
                self.__dict__.get("_client_auto_reconnecting", False)
                and self.__dict__.get("_client_auto_reconnect_target") is not None
                and not self.__dict__.get("_close_started", False)
            ):
                from app.network import (
                    IncorrectPassword,
                    PairingDeclined,
                    PairingRequired,
                    PeerIdentityChanged,
                    ServerAtCapacity,
                )

                control = getattr(source, "control_network", None)
                last_error = getattr(control, "last_error", None)
                if not isinstance(
                    last_error,
                    (
                        IncorrectPassword,
                        PairingDeclined,
                        PairingRequired,
                        PeerIdentityChanged,
                        ServerAtCapacity,
                    ),
                ):
                    reconnect_target = self._client_auto_reconnect_target
                    if (
                        reconnect_target.get("configured_network_id")
                        and self.__dict__.get("_client_auto_reconnect_attempt", 0) >= 6
                    ):
                        target_name = reconnect_target.get("name") or "Server"
                        self._cancel_client_auto_reconnect()
                        self._stop_cursor_spinner()
                        self._cn_active_network_id = None
                        self._cn_auto_connecting = False
                        if self.client is source:
                            self.client = None
                        try:
                            source.disconnect()
                        except Exception:
                            pass
                        self.client_disconnect_btn.pack_forget()
                        self.client_connect_btn.pack(side="left", padx=4)
                        self._update_swap_buttons()
                        self._set_status(
                            f"Status: Waiting for {target_name} on the local network...",
                            "gray",
                            error_code=OK,
                        )
                        self._start_idle_cn_presence(
                            send_initial_burst=False,
                            reason="reconnect_listen",
                        )
                        return
                    if self.client is source:
                        self.client = None
                    if self.__dict__.get("_client_auto_reconnect_attempt", 0) >= 3:
                        target_name = (
                            self._client_auto_reconnect_target.get("name")
                            or "Server"
                        )
                        self._set_status(
                            f"Status: Reconnecting to {target_name}...\n{error_msg}",
                            "orange",
                            error_code=CLIENT_CONNECTION_FAILED,
                        )
                        self.ensure_visible()
                    self._schedule_client_auto_reconnect()
                    return
                self._cancel_client_auto_reconnect()
                self.client_disconnect_btn.pack_forget()
                self.client_connect_btn.pack(side="left", padx=4)
                self.ensure_visible()
            self._update_swap_buttons()
            self._set_status(
                f"Status: Connection failed\n{error_msg}",
                "red",
                error_code=CLIENT_CONNECTION_FAILED,
                client_name=getattr(source, "windows_name", None),
                client_specific=True,
            )

    def _start_server_display_monitor(self, source):
        self._stop_server_display_monitor()
        editor = self.__dict__.get("topology_editor")
        if editor is None:
            return False
        server_id = editor.state.draft.server_id
        initial_group = next(
            placed.group
            for placed in editor.state.draft.machines
            if placed.group.machine_id == server_id
        )
        monitor = DisplayChangeMonitor(
            WindowsDisplayDiscovery(),
            server_id,
            socket.gethostname(),
            lambda group: self.after(
                0,
                lambda: self._apply_local_display_change(source, group),
            ),
        )
        self._server_display_monitor = monitor
        try:
            monitor.start(initial_group)
        except Exception as error:
            self._server_display_monitor = None
            logger.error(
                "Could not start Server display monitor (%s)",
                error_name(error),
            )
            return False
        return True

    def _stop_server_display_monitor(self):
        monitor = self.__dict__.get("_server_display_monitor")
        self._server_display_monitor = None
        if monitor is not None:
            monitor.stop()

    def _apply_local_display_change(self, source, group):
        if self.server is not source:
            return False
        refreshed = self.topology_editor.refresh_machine(group)
        if not refreshed:
            client_groups = tuple(
                placed.group
                for placed in self.topology_editor.state.draft.machines
                if placed.group.machine_id != group.machine_id
            )
            refreshed = self.topology_editor.state.reconcile_draft(
                group,
                client_groups,
            )
            self.topology_editor._render()
        if refreshed:
            self._show_display_change_warning(group)
        return refreshed

    def _show_display_change_warning(self, group):
        toast = self.__dict__.get("display_warning_toast")
        if toast is not None:
            toast.show(group)
        self._set_status(
            f"Status: {group.windows_name} displays changed. "
            "Press Reset to rebuild mouse routing.",
            "orange",
            error_code=CLIENT_DISPLAYS_CHANGED,
            client_name=group.windows_name,
            client_specific=True,
        )

    def _show_client_disconnect_warning(self, windows_name):
        toast = self.__dict__.get("display_warning_toast")
        if toast is not None:
            toast.show_connection_lost(windows_name)

    def _hide_connection_toasts(self):
        topology_toast = self.__dict__.get("topology_toast")
        if topology_toast is not None:
            topology_toast.hide()
        warning_toast = self.__dict__.get("display_warning_toast")
        if warning_toast is not None:
            warning_toast.hide()
        self._hide_layout_flash()

    def _intentional_disconnect_ids(self):
        session_ids = self.__dict__.get(
            "_intentional_disconnect_session_ids"
        )
        if session_ids is None:
            session_ids = set()
            self._intentional_disconnect_session_ids = session_ids
        return session_ids

    def stop_server(self):
        stopped_cn_id = self.__dict__.get("_cn_active_network_id")
        if not stopped_cn_id:
            server_obj = self.__dict__.get("server")
            stopped_cn_id = getattr(server_obj, "configured_network_id", None) if server_obj is not None else None
        if not stopped_cn_id:
            matched = self._current_configured_network_match()
            if matched is not None:
                stopped_cn_id = matched.network_id
        if stopped_cn_id and not self.__dict__.get("_close_started", False):
            try:
                self._get_cn_store().mark_manual_disconnect(stopped_cn_id)
            except Exception:
                pass
        self._stop_cursor_spinner()
        self._cn_active_network_id = None
        self._cn_pending_topology = None
        self._cn_auto_connecting = False
        self._cancel_role_swap()
        self._clear_auto_restore_topology()
        self._close_remote_view()
        toggle = self.__dict__.get('remote_mode_toggle')
        if toggle is not None:
            toggle.configure(state='normal')
        self._is_reloading = False
        self._reload_restore_pending = None
        self._reload_layout_snapshot = None
        self._stop_server_display_monitor()
        self._hide_connection_toasts()
        if self.server:
            server = self.server
            registry = getattr(server, "session_registry", None)
            if registry is not None:
                self._intentional_disconnect_ids().update(
                    session.session_id
                    for session in registry.active_sessions()
                )
            self._server_stopping = True
            try:
                if getattr(server, 'control_connected', False) and getattr(server, 'control_network', None):
                    try:
                        self._notify_ready_clients(
                            server,
                            {
                                'type': 'disconnect_notice',
                                'reason': 'server_stopping',
                            },
                        )
                        time.sleep(0.05)
                    except Exception:
                        pass
                server.stop()
                self.server = None
            finally:
                self._server_stopping = False
        self.server_stop_btn.pack_forget()
        self.server_start_btn.pack(side="left", padx=4)
        self._update_swap_buttons()
        editor = self.__dict__.get("topology_editor")
        if editor is not None:
            self._set_topology_action_mode("apply")
        self._set_status("Status: Server stopped", "gray", error_code=OK)
        self.ensure_visible()
        if not self.__dict__.get("_close_started", False):
            self._start_idle_cn_presence(
                send_initial_burst=False,
                reason="manual_stop",
            )

    def _stop_server_for_role_swap(self, server):
        self._clear_auto_restore_topology()
        self._close_remote_view()
        toggle = self.__dict__.get('remote_mode_toggle')
        if toggle is not None:
            toggle.configure(state='normal')
        self._is_reloading = False
        self._reload_restore_pending = None
        self._reload_layout_snapshot = None
        self._stop_server_display_monitor()
        self._hide_connection_toasts()
        if server is not None:
            registry = getattr(server, "session_registry", None)
            if registry is not None:
                self._intentional_disconnect_ids().update(
                    session.session_id
                    for session in registry.active_sessions()
                )
            self._server_stopping = True
            try:
                server.stop()
                if self.server is server:
                    self.server = None
            finally:
                self._server_stopping = False
        self.server_stop_btn.pack_forget()
        self.server_start_btn.pack(side="left", padx=4)
        editor = self.__dict__.get("topology_editor")
        if editor is not None:
            self._set_topology_action_mode("apply")
        self._update_swap_buttons()

    def _disconnect_client_for_role_swap(self, client):
        self._cancel_client_auto_reconnect()
        self._hide_connection_toasts()
        if self.client is client:
            self.client = None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        self.client_disconnect_btn.pack_forget()
        self.client_connect_btn.pack(side="left", padx=4)
        self.client_connect_btn.configure(state="normal")
        self._set_client_resolved_ip_hint(self._selected_saved_server_mac_hint())
        self._update_swap_buttons()

    def disconnect_client(self, target_client=None, *, _preserve_auto_reconnect=False):
        if target_client is not None and self.client is not target_client:
            return
        manual_disconnect = target_client is None
        if manual_disconnect:
            self._stop_cursor_spinner()
            stopped_cn_id = self.__dict__.get("_cn_active_network_id")
            if not stopped_cn_id:
                cn_target = self.__dict__.get("_cn_auto_connect_target")
                if isinstance(cn_target, dict) and cn_target.get("network") is not None:
                    stopped_cn_id = cn_target["network"].network_id
            if not stopped_cn_id:
                reconnect_target = self.__dict__.get("_client_auto_reconnect_target")
                if isinstance(reconnect_target, dict):
                    stopped_cn_id = reconnect_target.get("configured_network_id")
            if not stopped_cn_id:
                active_client = self.__dict__.get("client")
                client_cn = getattr(active_client, "configured_network", None) if active_client is not None else None
                if client_cn is not None:
                    stopped_cn_id = client_cn.network_id
            if not stopped_cn_id:
                matched = self._current_configured_network_match()
                if matched is not None:
                    stopped_cn_id = matched.network_id
            if stopped_cn_id and not self.__dict__.get("_close_started", False):
                try:
                    self._get_cn_store().mark_manual_disconnect(stopped_cn_id)
                except Exception:
                    pass
            self._cancel_cn_auto_connect()
            self._stop_cursor_spinner()
            self._cn_active_network_id = None
            self._cn_auto_connecting = False
            self._is_reloading = False
            self._cancel_role_swap()
        elif not _preserve_auto_reconnect:
            self._cancel_cn_auto_connect()
            self._stop_cursor_spinner()
            self._cn_active_network_id = None
            self._cn_auto_connecting = False
        if not _preserve_auto_reconnect:
            self._cancel_client_auto_reconnect()
        self._hide_connection_toasts()
        client = self.client if target_client is None else target_client
        if self.client is client:
            self.client = None
        if client:
            if getattr(client, 'control_connected', False) and getattr(client, 'control_network', None):
                try:
                    client.control_network.send_message({'type': 'disconnect_notice', 'reason': 'client_disconnecting'})
                    time.sleep(0.05)
                except Exception:
                    pass
            client.disconnect()
        if self.client is None and not _preserve_auto_reconnect:
            self.client_disconnect_btn.pack_forget()
            self.client_connect_btn.pack(side="left", padx=4)
            self.client_connect_btn.configure(state="normal")
            self._set_client_resolved_ip_hint(self._selected_saved_server_mac_hint())
            self._update_swap_buttons()
            self._set_status("Status: Disconnected", "gray", error_code=OK)
            self.ensure_visible()
            if not self.__dict__.get("_close_started", False):
                self._start_idle_cn_presence(
                    send_initial_burst=False,
                    reason="manual_disconnect" if manual_disconnect else "peer_disconnected",
                )

    def reconnect_client(self):
        logger.info("GUI: Initiating client reconnect...")
        self._is_reloading = True
        self.after(3000, lambda: setattr(self, '_is_reloading', False))
        old_client = self.client
        self._set_status(
            "Status: Reloading connection...", "orange", error_code=OK
        )
        if old_client:
            try:
                old_client.disconnect()
            except Exception:
                pass
        self.after(500, self.connect_client)

    def _save_connected_client_machine(self, session, *, windows_name=None):
        if session is None:
            return
        peer_mac = getattr(session, "peer_mac", None)
        if not peer_mac:
            return
        prefs = self.__dict__.get("preferences")
        if prefs is None or not hasattr(prefs, "save_machine"):
            return
        try:
            prefs.save_machine(
                "client",
                mac=peer_mac,
                name=windows_name or getattr(session, "windows_name", None) or peer_mac,
                machine_id=getattr(session, "peer_identity", None),
            )
        except Exception as error:
            logger.debug("Could not save connected client machine (%s)", error_name(error))

    def _on_server_client_connected(self, data):
        session_id = (data or {}).get("session_id")
        server = self.server

        def on_gui():
            self._stop_cursor_spinner()
            self._set_status(
                "Status: Client Connected!", "green", error_code=OK
            )
            auto_restoring_peer = False
            if self.server is server and server is not None and session_id is not None:
                registry = getattr(server, "session_registry", None)
                session = registry.get(session_id) if registry is not None else None
                self._save_connected_client_machine(session)
                if session is not None:
                    cn_id = (
                        getattr(session, "configured_network_id", None)
                        or self.__dict__.get("_cn_active_network_id")
                    )
                    if cn_id:
                        try:
                            self._get_cn_store().update_member_metadata(
                                cn_id,
                                session.peer_identity,
                                windows_name=getattr(session, "windows_name", None),
                                mac=getattr(session, "peer_mac", None),
                            )
                        except Exception:
                            pass
                peer_id = getattr(session, "peer_identity", None) if session is not None else None
                if peer_id and peer_id in self.__dict__.get("_auto_restore_machine_ids", set()):
                    auto_restoring_peer = True
            self._update_swap_buttons()
            if (
                not auto_restoring_peer
                and not self.__dict__.get("_role_swap_in_progress", False)
                and self.__dict__.get("_cn_pending_topology") is None
                and not self.__dict__.get("_cn_auto_connecting", False)
            ):
                self.ensure_visible()

        self.after(0, on_gui)

    def _on_server_display_inventory(self, source, data):
        if self.server is not source:
            return
        try:
            group = display_group_from_message(data.get("inventory"))
        except Exception as error:
            logger.error("Rejected Client display inventory (%s)", error_name(error))
            return
        session_id = data.get("session_id")
        registry = getattr(source, "session_registry", None)
        session = registry.get(session_id) if registry is not None and session_id else None
        if session_id is not None and session is None:
            logger.warning("Ignored display inventory from a closed Client session")
            return
        if session is not None and group.machine_id != session.peer_identity:
            logger.warning("Rejected display inventory whose machine identity did not match its session")
            return
        if session is not None:
            session.display_inventory = group
        display_changed = data.get("reason") == "display_changed"

        def add_to_draft():
            if self.server is not source:
                return
            if session is not None:
                self._save_connected_client_machine(session, windows_name=group.windows_name)
            if self._record_topology_rescan_inventory(
                source,
                session_id,
                group,
            ):
                return
            pending_swap = self.__dict__.get("_pending_role_swap_layout")
            if (
                pending_swap is not None
                and not display_changed
                and (
                    not pending_swap.get("expected_client_id")
                    or pending_swap["expected_client_id"] == group.machine_id
                )
            ):
                self._cancel_after_timer("_pending_role_swap_wait_timer")
                self._pending_role_swap_layout = None
                plan = pending_swap.get("layout_plan")
                server_id = getattr(source, "server_machine_id", self.topology_editor.state.active.server_id)
                try:
                    server_group = WindowsDisplayDiscovery().discover(
                        server_id,
                        socket.gethostname(),
                    )
                except Exception as error:
                    logger.error("Could not discover swapped Server displays (%s)", error_name(error))
                    server_group = next(
                        (
                            placed.group
                            for placed in self.topology_editor.state.draft.machines
                            if placed.group.machine_id == self.topology_editor.state.draft.server_id
                        ),
                        None,
                    )
                if server_group is not None and self.topology_editor.state.active.server_id != server_id:
                    reanchored = DraftTopology(
                        server_id=server_id,
                        machines=(PlacedMachine(server_group, 0, 0),),
                    ).validate()
                    if reanchored.is_valid:
                        self.topology_editor.state.active = reanchored.validated.activate(
                            version=self.topology_editor.state.active.version
                        )
                placements = {group.machine_id: plan.new_client_placement} if plan is not None else None
                if server_group is not None:
                    self.topology_editor.state.reconcile_draft(
                        server_group,
                        (group,),
                        placements=placements,
                    )
                else:
                    self.topology_editor.add_client(group)
                if session is not None:
                    self.topology_editor.set_client_color(
                        group.machine_id,
                        session.color,
                    )
                self.topology_editor._render()
                displays_match = (
                    plan is not None
                    and (
                        plan.expected_server_group is None
                        or (
                            server_group is not None
                            and _displays_match_layout(plan.expected_server_group, server_group)
                        )
                    )
                    and (
                        plan.expected_client_group is None
                        or _displays_match_layout(plan.expected_client_group, group)
                    )
                )
                if (
                    plan is not None
                    and plan.auto_apply
                    and displays_match
                    and self.topology_editor.state.draft.validate().is_valid
                ):
                    self._swap_auto_applying = True
                    self.topology_editor.apply_current_draft()
                    return
                self._cancel_role_swap()
                if source.control_connected:
                    color = (
                        session.color
                        if session is not None
                        else self.topology_editor.state.client_color(group.machine_id)
                    )
                    message = {
                        "type": "topology_identify",
                        "color": color,
                        "connection_state": "connected",
                    }
                    if session_id is None:
                        source.control_network.send_message(message)
                    else:
                        source.control_network.send_message(message, session_id=session_id)
                self._set_status(
                    "Status: Roles swapped — Client connected. Press Apply to start routing.",
                    "green",
                    error_code=OK,
                )
                return
            if not self.topology_editor.add_client(group):
                self._set_status(
                    "Status: Client connected but no free topology position is available.",
                    "orange",
                    error_code=CLIENT_TOPOLOGY_POSITION_UNAVAILABLE,
                    client_name=group.windows_name,
                    client_specific=True,
                )
                return
            if session is not None:
                self.topology_editor.set_client_color(
                    group.machine_id,
                    session.color,
                )
                placement = session.draft_placement
                snapshot = self.__dict__.get('_reload_layout_snapshot')
                if placement is None and snapshot is not None:
                    placement = next(((p.x, p.y) for p in snapshot.machines
                                      if p.group.machine_id == group.machine_id), None)
                if placement is not None:
                    self.topology_editor.state.move_machine(
                        group.machine_id,
                        placement[0],
                        placement[1],
                    )
                    self.topology_editor._render()
            pending_cn_topo = self.__dict__.get("_cn_pending_topology")
            if (
                pending_cn_topo is None
                and not display_changed
                and self.__dict__.get("_reload_restore_pending") is None
            ):
                active_cn_id = (
                    self.__dict__.get("_cn_active_network_id")
                    or getattr(source, "configured_network_id", None)
                    or (getattr(session, "configured_network_id", None) if session is not None else None)
                )
                if active_cn_id:
                    active_ids = {
                        getattr(getattr(placed, "group", None), "machine_id", None)
                        for placed in getattr(self.topology_editor.state.active, "machines", ())
                    }
                    if group.machine_id not in active_ids or getattr(source, "routing_suspended", False):
                        try:
                            saved_net = self._get_cn_store().find_network(active_cn_id)
                            if saved_net is not None and saved_net.member_by_id(group.machine_id) is not None:
                                if saved_net.topology is not None:
                                    pending_cn_topo = _resolve("deserialize_topology_for_network")(saved_net.topology)
                                elif (
                                    group.machine_id in active_ids
                                    and len(getattr(self.topology_editor.state.active, "machines", ())) >= 2
                                ):
                                    pending_cn_topo = self.topology_editor.state.active
                                self._cn_pending_topology = pending_cn_topo
                        except Exception:
                            pending_cn_topo = None
            if (
                not display_changed
                and pending_cn_topo is not None
                and self.__dict__.get("_reload_restore_pending") is None
            ):
                expected_client_ids = {
                    placed.group.machine_id
                    for placed in pending_cn_topo.machines
                    if placed.group.machine_id != pending_cn_topo.server_id
                }
                registry = getattr(source, "session_registry", None)
                ready_sessions = tuple(registry.ready_sessions()) if registry is not None else ()
                ready_by_id = {
                    item.peer_identity: item
                    for item in ready_sessions
                    if item.display_inventory is not None
                }
                matched_ready_ids = expected_client_ids & set(ready_by_id.keys())
                if matched_ready_ids:
                    matched_all = True
                    placements = {}
                    for cid in matched_ready_ids:
                        saved_placed = next(
                            p for p in pending_cn_topo.machines if p.group.machine_id == cid
                        )
                        actual_group = ready_by_id[cid].display_inventory
                        if not _displays_match_layout(saved_placed.group, actual_group):
                            matched_all = False
                            break
                        placements[cid] = (saved_placed.x, saved_placed.y)
                    if matched_all:
                        for cid, (px, py) in placements.items():
                            self.topology_editor.state.move_machine(cid, px, py)
                        self.topology_editor._render()
                        if expected_client_ids.issubset(ready_by_id):
                            self._cn_pending_topology = None
                        if self.topology_editor.state.draft.validate().is_valid:
                            self._clear_auto_restore_topology()
                            warning_toast = self.__dict__.get("display_warning_toast")
                            hide_warning = None if warning_toast is None else getattr(warning_toast, "hide", None)
                            if callable(hide_warning):
                                hide_warning()
                            self._cn_auto_applying = True
                            self.topology_editor.apply_current_draft()
                            return
                    else:
                        self._cn_pending_topology = None
                        self._cn_auto_connecting = False
                        self.ensure_visible()
            auto_ids = self.__dict__.get("_auto_restore_machine_ids")
            auto_snapshot = self.__dict__.get("_auto_restore_topology_snapshot")
            if (
                not display_changed
                and auto_ids is not None
                and group.machine_id in auto_ids
                and auto_snapshot is not None
                and self.__dict__.get("_reload_restore_pending") is None
            ):
                saved_placed = next(
                    (
                        placed
                        for placed in auto_snapshot.machines
                        if placed.group.machine_id == group.machine_id
                    ),
                    None,
                )
                if saved_placed is not None and _displays_match_layout(saved_placed.group, group):
                    self.topology_editor.state.move_machine(
                        group.machine_id,
                        saved_placed.x,
                        saved_placed.y,
                    )
                    self.topology_editor._render()
                    auto_ids.discard(group.machine_id)
                    if not auto_ids:
                        timer = self.__dict__.get("_auto_restore_warning_timer")
                        self._auto_restore_warning_timer = None
                        if timer is not None:
                            try:
                                self.after_cancel(timer)
                            except Exception:
                                pass
                        warning_toast = self.__dict__.get("display_warning_toast")
                        if warning_toast is not None:
                            warning_toast.hide()
                        self._auto_restore_topology_snapshot = None
                        self._auto_restoring_topology = True
                        self.topology_editor.apply_current_draft()
                else:
                    self._clear_auto_restore_topology()
                    self.ensure_visible()
            if (
                session is None
                and self.topology_editor.state.active.version == 0
                and len(self.topology_editor.state.active.machines) == 1
            ):
                legacy_positions = {
                    "right": (1, 0),
                    "left": (-1, 0),
                    "top": (0, -1),
                    "bottom": (0, 1),
                }
                x, y = legacy_positions[self.legacy_layout_position]
                self.topology_editor.state.move_machine(group.machine_id, x, y)
                self.topology_editor._render()
            server = self.server
            active_topology = self.topology_editor.state.active
            active_machines = getattr(active_topology, "machines", ())
            active_placed = next(
                (
                    placed
                    for placed in active_machines
                    if getattr(getattr(placed, "group", None), "machine_id", None) == group.machine_id
                ),
                None,
            )
            already_active_same_layout = (
                getattr(active_topology, "version", 0) > 0
                and active_placed is not None
                and server is not None
                and not getattr(server, "routing_suspended", False)
                and _displays_match_layout(active_placed.group, group)
            )
            if (
                not display_changed
                and not already_active_same_layout
                and server is not None
                and server.control_connected
            ):
                color = (
                    session.color
                    if session is not None
                    else self.topology_editor.state.client_color(group.machine_id)
                )
                message = {
                    "type": "topology_identify",
                    "color": color,
                    "connection_state": "connected",
                }
                if session_id is None:
                    server.control_network.send_message(message)
                else:
                    server.control_network.send_message(
                        message,
                        session_id=session_id,
                    )
            if display_changed:
                self._show_display_change_warning(group)

        self.after(0, add_to_draft)

    def _on_topology_identify(self, source, data):
        def show():
            if self.client is not source or source.display_group is None:
                return
            self.topology_toast.show(
                source.display_group,
                data.get("color", CLIENT_COLORS[0]),
                data.get("connection_state", "connected"),
            )

        self.after(0, show)

    def _on_candidate_pending_toast(self, source, data):
        def show():
            if self.client is not source:
                return
            if source.display_group is None:
                try:
                    source.display_group = source.display_discovery.discover(
                        source.machine_id,
                        source.windows_name,
                    )
                except Exception as error:
                    logger.error(
                        "Could not identify pending Client displays (%s)",
                        error_name(error),
                    )
                    return
            self.topology_toast.show(
                source.display_group,
                data.get("color", _resolve("PENDING_CLIENT_COLOR")),
                "waiting for Server",
            )

        self.after(0, show)

    def _on_server_candidate_pending(self, source, data):
        if self.server is not source:
            return
        self.after(
            0,
            lambda: self._show_replacement_prompt(source, data),
        )

    def _show_replacement_prompt(self, source, data):
        if self.server is not source:
            return
        candidate_id = data.get("candidate_id") or data.get("session_id")
        pending = source.session_registry.pending_candidate()
        if pending is None or pending.session_id != candidate_id:
            return
        self.ensure_visible()
        previous = self.__dict__.get("_replacement_dialog")
        if previous is not None:
            try:
                previous.destroy()
            except Exception:
                pass
        dialog = ctk.CTkToplevel(self)
        apply_window_icon(dialog)
        install_keyboard_navigation(dialog)
        self._replacement_dialog = dialog
        dialog.title("Two-Client Limit")
        dialog.geometry("360x260")
        dialog.resizable(False, False)
        dialog.transient(self)
        ctk.CTkLabel(
            dialog,
            text=(
                f"{pending.label} wants to connect.\n"
                "Conduit supports two Clients. Choose one to replace.\n"
                "This request closes automatically in 15 seconds."
            ),
            wraplength=320,
            justify="left",
        ).pack(fill="x", padx=20, pady=(20, 12))

        def choose(decision, replace_session_id=None):
            try:
                self._resolve_replacement_candidate(
                    source,
                    candidate_id,
                    decision,
                    replace_session_id=replace_session_id,
                )
            except (KeyError, RuntimeError, ValueError):
                pass
            finally:
                if self.__dict__.get("_replacement_dialog") is dialog:
                    self._replacement_dialog = None
                try:
                    dialog.destroy()
                except Exception:
                    pass

        candidate_decision = _resolve("CandidateDecision")
        for session in source.session_registry.active_sessions():
            ctk.CTkButton(
                dialog,
                text=f"Replace {session.label}",
                command=lambda session_id=session.session_id: choose(
                    candidate_decision.REPLACE,
                    session_id,
                ),
            ).pack(fill="x", padx=34, pady=4)
        ctk.CTkButton(
            dialog,
            text="Reject",
            fg_color="#374151",
            command=lambda: choose(candidate_decision.REJECT),
        ).pack(fill="x", padx=34, pady=4)
        dialog.protocol(
            "WM_DELETE_WINDOW",
            lambda: choose(candidate_decision.REJECT),
        )
        dialog.after(
            15000,
            lambda: choose(candidate_decision.REJECT),
        )

    def _resolve_replacement_candidate(
        self,
        source,
        candidate_id,
        decision,
        *,
        replace_session_id=None,
    ):
        if self.server is not source:
            return None
        registry = source.session_registry
        pending = registry.pending_candidate()
        if pending is None or pending.session_id != candidate_id:
            return None
        placement = None
        replaced_machine_id = None
        candidate_decision = _resolve("CandidateDecision")
        if candidate_decision(decision) is candidate_decision.REPLACE:
            target = registry.get(replace_session_id)
            if target is None:
                raise KeyError(replace_session_id)
            router = getattr(source, 'input_router', None)
            if router is not None:
                router.destination_lost(target.session_id)
            replaced_machine_id = target.peer_identity
            placement = next(
                (
                    (placed.x, placed.y)
                    for placed in self.topology_editor.state.draft.machines
                    if placed.group.machine_id == replaced_machine_id
                ),
                None,
            )
        resolution = registry.resolve_candidate(
            decision,
            replace_session_id=replace_session_id,
        )
        if resolution.outcome.value == "admitted":
            promoted = registry.get(resolution.session_id)
            if promoted is not None:
                promoted.draft_placement = placement
            if replaced_machine_id is not None:
                self.topology_editor.remove_client(replaced_machine_id)
        broadcast = getattr(source, "_broadcast_role_swap_availability", None)
        if callable(broadcast):
            broadcast()
        return resolution

    def _hide_topology_toast(self, source):
        if self.client is not source:
            return
        self.after(0, self.topology_toast.hide)

    def _begin_topology_rescan(self):
        server_id = self.topology_editor.state.draft.server_id
        try:
            server_group = WindowsDisplayDiscovery().discover(
                server_id,
                socket.gethostname(),
            )
        except Exception as error:
            logger.error("Could not rescan Server displays (%s)", error_name(error))
            self._reveal_reload_layout_failure()
            self._set_status(
                "Status: Displays could not be rescanned. The previous layout is still active.",
                "red",
                error_code=SERVER_DISPLAY_RESCAN_FAILED,
            )
            return False
        monitor = self.__dict__.get("_server_display_monitor")
        if monitor is not None:
            monitor.update_baseline(server_group)

        server = self.server
        placements = {
            placed.group.machine_id: (placed.x, placed.y)
            for placed in self.topology_editor.state.draft.machines
        }
        registry = None if server is None else getattr(
            server,
            "session_registry",
            None,
        )
        sessions = tuple(
            () if registry is None else registry.ready_sessions()
        )
        placements.update({
            session.peer_identity: session.draft_placement
            for session in sessions
            if getattr(session, "draft_placement", None) is not None
        })
        if server is None or not server.control_connected or not sessions:
            self.topology_editor.state.reconcile_draft(
                server_group,
                (),
                placements=placements,
            )
            self.topology_editor._render()
            return True
        pending = {
            "source": server,
            "waiting": frozenset(session.session_id for session in sessions),
            "received": set(),
            "server_group": server_group,
            "inventories": {},
            "placements": placements,
        }
        self._pending_topology_rescan = pending
        sent = all(
            server.control_network.send_message(
                {"type": "display_inventory_request"},
                session_id=session.session_id,
            )
            for session in sessions
        )
        if not sent:
            self._pending_topology_rescan = None
            self._reveal_reload_layout_failure()
            self._set_status(
                "Status: Client displays could not be rescanned. The previous layout is still active.",
                "red",
                error_code=CLIENT_DISPLAY_RESCAN_FAILED,
                client_specific=True,
            )
            return False
        self._set_status(
            "Status: Rescanning displays...", "orange", error_code=OK
        )
        self.after(3000, lambda: self._expire_topology_rescan(pending))
        return False

    def _record_topology_rescan_inventory(self, source, session_id, group=None):
        pending = self.__dict__.get("_pending_topology_rescan")
        if not isinstance(pending, dict) or pending.get("source") is not source:
            return False
        if session_id not in pending["waiting"]:
            return False
        if group is None:
            return False
        pending.setdefault("inventories", {})[session_id] = group
        pending["received"].add(session_id)
        if pending["received"] != set(pending["waiting"]):
            return True
        self._pending_topology_rescan = None
        client_groups = tuple(
            pending["inventories"][item]
            for item in sorted(pending["waiting"])
        )
        self.topology_editor.state.reconcile_draft(
            pending["server_group"],
            client_groups,
            placements=pending.get("placements"),
        )
        registry = getattr(source, "session_registry", None)
        if registry is not None:
            for session_id, group in pending["inventories"].items():
                session = registry.get(session_id)
                if session is not None:
                    self.topology_editor.state.set_client_color(
                        group.machine_id,
                        session.color,
                    )
        self.topology_editor._render()
        self.topology_editor.apply_current_draft()
        return True

    def _expire_topology_rescan(self, pending):
        if self.__dict__.get("_pending_topology_rescan") is not pending:
            return
        self._pending_topology_rescan = None
        self._reveal_reload_layout_failure()
        self._set_status(
            "Status: Client display rescan timed out. The previous layout is still active.",
            "red",
            error_code=CLIENT_DISPLAY_RESCAN_TIMEOUT,
            client_specific=True,
        )

    def _on_topology_apply(self, result, candidate):
        if (
            not self.__dict__.get("_auto_restoring_topology", False)
            and not self.__dict__.get("_reload_auto_applying", False)
            and not self.__dict__.get("_swap_auto_applying", False)
            and not self.__dict__.get("_cn_auto_applying", False)
        ):
            self._clear_auto_restore_topology()
        if not result.is_valid:
            auto_restoring = bool(
                self.__dict__.get("_auto_restoring_topology", False)
            )
            swap_auto_applying = bool(
                self.__dict__.get("_swap_auto_applying", False)
            )
            self._auto_restoring_topology = False
            if swap_auto_applying:
                self._cancel_role_swap()
                self.ensure_visible()
            if auto_restoring:
                self.ensure_visible()
            self._reveal_reload_layout_failure()
            self._set_status(
                "Status: Layout is not connected. Move every Client onto a full grid edge.",
                "red",
                error_code=TOPOLOGY_DISCONNECTED,
            )
            return False
        server = self.server
        if server is not None:
            self._set_status(
                "Status: Resetting machine layout...", "orange", error_code=OK
            )

            def persist(topology):
                if self.server is not server:
                    return False
                self.preferences.save_active_topology(topology)
                return True

            server.apply_topology_candidate(
                candidate,
                on_persist=persist,
                on_complete=lambda success: self.after(
                    0,
                    lambda: self._finish_topology_apply(
                        server,
                        candidate,
                        success,
                    ),
                ),
                center_cursor=False,
            )
            return False
        try:
            self._auto_restoring_topology = False
            self.preferences.save_active_topology(candidate)
            self._set_status(
                "Status: Machine layout reset", "green", error_code=OK
            )
            return True
        except Exception as error:
            self._auto_restoring_topology = False
            logger.error("Could not apply topology (%s)", error_name(error))
            self._set_status(
                "Status: Layout could not be applied. The previous layout is still active.",
                "red",
                error_code=TOPOLOGY_LOCAL_APPLY_FAILED,
            )
            return False

    def _finish_topology_apply(self, source, candidate, success):
        if self.server is not source:
            return
        reload_auto_applying = bool(
            self.__dict__.get("_reload_auto_applying", False)
        )
        auto_restoring = bool(
            self.__dict__.get("_auto_restoring_topology", False)
        )
        swap_auto_applying = bool(
            self.__dict__.get("_swap_auto_applying", False)
        )
        cn_auto_applying = bool(
            self.__dict__.get("_cn_auto_applying", False)
        )
        if not success:
            self._auto_restoring_topology = False
            self._cn_auto_applying = False
            self._cn_auto_connecting = False
            if swap_auto_applying:
                self._cancel_role_swap()
                self.ensure_visible()
                self._reveal_reload_layout_failure()
                self._set_status(
                    "Status: Role swap failed — Client did not accept the layout.",
                    "red",
                    error_code=ROLE_SWAP_FAILED,
                    client_specific=True,
                )
                return
            if auto_restoring or cn_auto_applying:
                self.ensure_visible()
            self._reveal_reload_layout_failure()
            self._set_status(
                "Status: Client did not accept the layout. The previous layout is still active.",
                "red",
                error_code=CLIENT_TOPOLOGY_REJECTED,
                client_specific=True,
            )
            return
        self.topology_editor.state.commit(candidate)
        warning_toast = self.__dict__.get("display_warning_toast")
        hide_warning = None if warning_toast is None else getattr(warning_toast, "hide", None)
        if callable(hide_warning):
            hide_warning()
        self._sync_remote_primary(candidate)
        self._reload_auto_applying = False
        self._auto_restoring_topology = False
        self._swap_auto_applying = False
        self._cn_auto_applying = False
        self._set_topology_action_mode("reset")
        self._auto_update_configured_network(
            source,
            candidate,
            swap_auto_applying=swap_auto_applying,
            cn_auto_applying=cn_auto_applying,
        )
        self._role_swap_cn_id = None
        applied_machine_ids = {
            placed.group.machine_id for placed in candidate.machines
        }
        for session in source.session_registry.active_sessions():
            if (
                session.peer_identity in applied_machine_ids
                and session.replacement_color is not None
                and source.session_registry.activate_replacement(
                    session.session_id
                )
            ):
                self.topology_editor.set_client_color(
                    session.peer_identity,
                    session.color,
                )
        self.topology_editor._render()
        flash_cells = None
        flash_duration_ms = None
        if cn_auto_applying:
            session_colors = {
                session.peer_identity: session.color
                for session in source.session_registry.ready_sessions()
                if getattr(session, "color", None)
            }
            flash_cells = _resolve("serialize_layout_flash_cells")(candidate, session_colors)
            flash_duration_ms = _resolve("LAYOUT_FLASH_DURATION_MS")
        if self.server is not None and self.server.control_connected:
            applied_msg = {'type': 'topology_applied'}
            if flash_cells:
                applied_msg['layout_flash'] = {
                    'cells': flash_cells,
                    'duration_ms': flash_duration_ms,
                }
            self._notify_ready_clients(
                self.server,
                applied_msg,
            )
        if swap_auto_applying:
            self._cancel_role_swap()
            self._set_status(
                "Status: Roles swapped — active as Server",
                "green",
                error_code=OK,
            )
            broadcaster = getattr(source, "_broadcast_role_swap_availability", None)
            if callable(broadcaster):
                broadcaster()
        else:
            self._set_status(
                "Status: Machine layout reset", "green", error_code=OK
            )
        if cn_auto_applying:
            self._cn_auto_connecting = False
            set_daemon = self.__dict__.get("set_daemon_mode")
            if set_daemon is None and "tk" in self.__dict__:
                set_daemon = self.set_daemon_mode
            if set_daemon is not None:
                set_daemon(True)
            send_sync = self.__dict__.get("_send_daemon_mode_sync")
            if send_sync is None and "tk" in self.__dict__:
                send_sync = self._send_daemon_mode_sync
            if send_sync is not None:
                send_sync(True)
            if flash_cells:
                parsed_cells = _resolve("parse_layout_flash_cells")(flash_cells)
                server_placed = next(
                    (
                        placed
                        for placed in candidate.machines
                        if placed.group.machine_id == candidate.server_id
                    ),
                    None,
                )
                primary_id = self._primary_display_id(
                    server_placed.group if server_placed is not None else None
                )
                active_key = (candidate.server_id, primary_id) if primary_id is not None else None
                self._flash_layout_banner(
                    parsed_cells,
                    active_key,
                    duration_ms=flash_duration_ms,
                )
        elif not reload_auto_applying and not auto_restoring and not swap_auto_applying:
            notice = self.__dict__.get("display_warning_toast")
            show_notice = (
                None if notice is None else getattr(
                    notice,
                    "show_background_mode",
                    None,
                )
            )
            if show_notice is not None:
                show_notice()
            toggle_background = self.__dict__.get("toggle_daemon_mode")
            if toggle_background is None and "tk" in self.__dict__:
                toggle_background = self.toggle_daemon_mode
            if toggle_background is not None:
                toggle_background()

    def _on_topology_cancel(self):
        self._clear_auto_restore_topology()
        self._pending_topology_rescan = None
        server = self.server
        if server is not None and getattr(server, "routing_suspended", False):
            self._reconcile_ready_topology_draft(server)
        if server is not None and server.control_connected:
            self._notify_ready_clients(
                server,
                {'type': 'topology_cancelled'},
            )
        self._set_status(
            "Status: Layout changes cancelled", "gray", error_code=OK
        )

    def _set_topology_action_mode(self, mode):
        editor = self.__dict__.get("topology_editor")
        setter = None if editor is None else getattr(
            editor,
            "set_action_mode",
            None,
        )
        return False if setter is None else bool(setter(mode))

    def _reconcile_ready_topology_draft(self, server):
        state = self.topology_editor.state
        try:
            server_group = WindowsDisplayDiscovery().discover(
                state.active.server_id,
                socket.gethostname(),
            )
        except Exception as error:
            logger.error(
                "Could not refresh the Server display anchor (%s)",
                error_name(error),
            )
            server_group = next(
                (
                    placed.group
                    for placed in state.draft.machines
                    if placed.group.machine_id == state.draft.server_id
                ),
                None,
            )
        if server_group is None:
            server_group = next(
                placed.group
                for placed in state.active.machines
                if placed.group.machine_id == state.active.server_id
            )
        registry = getattr(server, "session_registry", None)
        sessions = tuple(
            () if registry is None else registry.ready_sessions()
        )
        client_groups = tuple(
            session.display_inventory
            for session in sessions
            if session.display_inventory is not None
        )
        placements = {
            placed.group.machine_id: (placed.x, placed.y)
            for placed in state.draft.machines
        }
        placements.update({
            session.peer_identity: session.draft_placement
            for session in sessions
            if getattr(session, "draft_placement", None) is not None
        })
        state.reconcile_draft(
            server_group,
            client_groups,
            placements=placements,
        )
        self.topology_editor._render()

    def _on_tab_changed(self):
        tabview = self.__dict__.get("tabview")
        editor = self.__dict__.get("topology_editor")
        if (
            tabview is not None
            and editor is not None
            and tabview.get() == "Server (Host)"
        ):
            self.after(0, editor._render)

    @staticmethod
    def _notify_ready_clients(server, message):
        registry = getattr(server, "session_registry", None)
        if registry is None:
            return server.control_network.send_message(message)
        sessions = tuple(registry.ready_sessions())
        results = tuple(
            bool(server.control_network.send_message(
                message,
                session_id=session.session_id,
            ))
            for session in sessions
        )
        return all(results)
        
    def _on_server_client_disconnected(self, data):
        source = self.server
        session_id = data.get("session_id")
        windows_name = data.get("windows_name")
        intentional_disconnect = bool(
            self.__dict__.get("_server_stopping", False)
            or (
                session_id is not None
                and session_id in self._intentional_disconnect_ids()
            )
        )
        if session_id is not None:
            self._intentional_disconnect_ids().discard(session_id)
        if intentional_disconnect:
            self._clear_auto_restore_topology()
        editor = self.__dict__.get("topology_editor")
        machine_id = data.get("peer_identity")
        auto_restore_candidate = False
        if editor is not None:
            if machine_id and not windows_name:
                windows_name = next(
                    (
                        placed.group.windows_name
                        for placed in editor.state.draft.machines
                        if placed.group.machine_id == machine_id
                    ),
                    None,
                )
            active_topology = getattr(getattr(editor, "state", None), "active", None)
            if (
                not intentional_disconnect
                and machine_id
                and active_topology is not None
                and machine_id != active_topology.server_id
                and any(placed.group.machine_id == machine_id for placed in active_topology.machines)
            ):
                auto_restore_candidate = True

            def remove_disconnected_client():
                if machine_id:
                    editor.remove_client(machine_id)
                else:
                    editor.remove_clients_from_draft()
                state = getattr(editor, "state", None)
                if (
                    source is not None
                    and state is not None
                    and hasattr(state, "reconcile_draft")
                ):
                    self._reconcile_ready_topology_draft(source)
                if auto_restore_candidate and not self.__dict__.get("_close_started", False):
                    if self.__dict__.get("_auto_restore_topology_snapshot") is None:
                        self._auto_restore_topology_snapshot = active_topology
                    self.__dict__.setdefault("_auto_restore_machine_ids", set()).add(machine_id)
                    existing_timer = self.__dict__.get("_auto_restore_warning_timer")
                    if existing_timer is not None:
                        try:
                            self.after_cancel(existing_timer)
                        except Exception:
                            pass

                    def show_delayed_warning():
                        self._auto_restore_warning_timer = None
                        if self.server is source and machine_id in self.__dict__.get("_auto_restore_machine_ids", set()):
                            if windows_name:
                                self._show_client_disconnect_warning(windows_name)
                            self.ensure_visible()

                    self._auto_restore_warning_timer = self.after(8000, show_delayed_warning)
                elif windows_name and not intentional_disconnect:
                    self._show_client_disconnect_warning(windows_name)

            self.after(0, remove_disconnected_client)
        if source:
            def show_reset_required_if_active():
                if self.server is source:
                    if auto_restore_candidate:
                        label = windows_name or "Client"
                        self._set_status(
                            f"Status: {label} connection interrupted. Waiting for automatic reconnect...",
                            "orange",
                            error_code=OK,
                        )
                    else:
                        self._set_status(
                            "Status: Client disconnected. Mouse routing is paused; reconnect the layout and press Reset.",
                            "orange",
                            error_code=CLIENT_TOPOLOGY_DISCONNECTED,
                            client_name=windows_name,
                            client_specific=True,
                        )

            self.after(0, show_reset_required_if_active)
        self.after(0, self._update_swap_buttons)
        if intentional_disconnect or not auto_restore_candidate:
            self.ensure_visible()

    def _set_status(
        self,
        message,
        color="gray",
        white_text=None,
        show_ip=None,
        error_code="XX",
        client_name=None,
        client_specific=False,
    ):
        if show_ip is None:
            show_ip = message in ("Status: Idle", "Status: Server stopped", "Status: Disconnected")
        formatted_code = format_error_code(
            error_code,
            client_name=client_name,
            client_specific=client_specific,
        )
        code_line = f"Error Code {formatted_code}"
        if (
            color in {"red", "orange"}
            and formatted_code != OK
            and code_line not in message.splitlines()
        ):
            message = f"{message}\n{code_line}"
        write_status_message(
            self.status_text,
            message,
            color,
            white_text=white_text,
            show_ip=show_ip,
        )

    def _bring_window_to_front(self):
        attributes = getattr(self, "attributes", None)
        if callable(attributes):
            try:
                attributes("-topmost", True)
                attributes("-topmost", False)
            except Exception:
                pass

    def set_daemon_mode(self, hidden):
        """Set window visibility to background daemon mode (hidden) or visible mode."""
        def _apply():
            try:
                if hidden and self.state() != "withdrawn":
                    self.withdraw()
                    logger.info("[DAEMON] Conduit GUI hidden in background daemon mode.")
                elif not hidden and self.state() in ("withdrawn", "iconic"):
                    self.deiconify()
                    self.lift()
                    self._bring_window_to_front()
                    self.focus_force()
                    logger.info("[DAEMON] Conduit GUI unhidden from background daemon mode.")
            except Exception as error:
                logger.debug("Could not set daemon mode: %s", error_name(error))
        self.after(0, _apply)

    def toggle_daemon_mode(self):
        """Toggle background daemon mode locally and sync across network with connected peer."""
        is_currently_hidden = (self.state() == "withdrawn")
        target_hidden = not is_currently_hidden
        self.set_daemon_mode(target_hidden)
        self._send_daemon_mode_sync(target_hidden)

    def _send_daemon_mode_sync(self, hidden):
        """Send background daemon mode visibility state to connected peer."""
        msg = {'type': 'set_daemon_mode', 'hidden': hidden}
        if self.server and getattr(self.server, 'control_connected', False) and getattr(self.server, 'control_network', None):
            try:
                if isinstance(self.server, _resolve("ConduitServer")):
                    self.server.broadcast_cluster_command(
                        'set_daemon_mode',
                        {'hidden': hidden},
                    )
                else:
                    self.server.control_network.send_message(msg)
            except Exception as error:
                logger.debug("Could not send daemon mode sync from server: %s", error_name(error))
        elif self.client and getattr(self.client, 'control_connected', False) and getattr(self.client, 'control_network', None):
            try:
                self.client.control_network.send_message(msg)
            except Exception as error:
                logger.debug("Could not send daemon mode sync from client: %s", error_name(error))

    def _on_remote_daemon_mode(self, data):
        """Handle daemon mode sync message from remote peer."""
        hidden = data.get('hidden', False)
        self.set_daemon_mode(hidden)
        if self.server and data.get("peer_identity"):
            self.server.broadcast_cluster_command(
                "set_daemon_mode",
                {"hidden": hidden},
            )

    def ensure_visible(self):
        """Ensure the GUI window is restored to visible state (unless connection reload is in progress)."""
        if self.__dict__.get('_is_reloading', False):
            logger.info("[DAEMON] Skipping window restore because connection reload is in progress.")
            return

        def _show():
            try:
                if self.state() in ("withdrawn", "iconic"):
                    self.deiconify()
                    self.lift()
                    self._bring_window_to_front()
                    self.focus_force()
                    logger.info("[DAEMON] Conduit GUI restored to visibility.")
            except Exception as error:
                logger.debug("Could not ensure window visibility: %s", error_name(error))
        self.after(0, _show)

    def _on_emergency_exit_global(self):
        logger.warning(
            "[GUI] Global emergency exit triggered "
            "(Ctrl+Shift+Alt+Escape). Closing Conduit on both peers."
        )
        self._coordinate_app_shutdown(notify_peer=True)

    def _on_remote_app_shutdown(self, data):
        logger.warning("Authenticated peer requested Conduit shutdown.")
        self._coordinate_app_shutdown(
            notify_peer=bool(self.server and data.get("peer_identity"))
        )

    def _coordinate_app_shutdown(self, notify_peer):
        lock = self.__dict__.get("_shutdown_lock")
        if lock is None:
            lock = threading.Lock()
            self._shutdown_lock = lock
        with lock:
            if self.__dict__.get("_shutdown_started", False):
                return False
            self._shutdown_started = True

        self._is_reloading = False
        endpoints = [endpoint for endpoint in (self.server, self.client) if endpoint]
        for endpoint in endpoints:
            try:
                endpoint.prepare_app_shutdown()
            except Exception as error:
                logger.debug(
                    "Could not prepare endpoint for application shutdown (%s)",
                    error_name(error),
                )
        if notify_peer:
            endpoint = None
            if self.server and getattr(self.server, "control_connected", False):
                endpoint = self.server
            elif self.client and getattr(self.client, "control_connected", False):
                endpoint = self.client
            if endpoint is not None:
                try:
                    if isinstance(endpoint, _resolve("ConduitServer")):
                        endpoint.broadcast_cluster_command("shutdown_app")
                    else:
                        endpoint.control_network.send_message({"type": "shutdown_app"})
                except Exception as error:
                    logger.debug(
                        "Could not notify peer of application shutdown (%s)",
                        error_name(error),
                    )

        self.after(0, self.on_close)
        return True

    def _on_reload_connection_global(self):
        logger.warning("[GUI] Global connection reload triggered (Ctrl+Shift+Alt+R). Maintaining current window visibility.")
        self._is_reloading = True
        self.after(3000, lambda: setattr(self, '_is_reloading', False))
        if self.server:
            self._begin_reload_layout_restore(self.server)
            self.server._reload_connection()
        elif self.client:
            requester = getattr(self.client, "request_cluster_reload", None)
            if requester is None:
                self.reconnect_client()
            else:
                requester()

    def _on_remote_reload_connection(self, data):
        logger.info("[GUI] Remote peer triggered connection reload. Maintaining current window visibility.")
        self._is_reloading = True
        self.after(3000, lambda: setattr(self, '_is_reloading', False))
        if self.server and data.get("peer_identity"):
            self._begin_reload_layout_restore(self.server)
            self.server._reload_connection()

    def _begin_reload_layout_restore(self, source):
        if self.server is not source or self.__dict__.get('_reload_restore_pending') is not None:
            return
        editor = self.__dict__.get('topology_editor')
        if editor is None:
            return
        self._is_reloading = True
        self._reload_layout_snapshot = editor.state.active
        token = object()
        self._reload_restore_pending = token
        self.after(3000, lambda: self._restore_reload_layout(source, token))

    def _restore_reload_layout(self, source, token):
        if self.server is not source or self.__dict__.get('_reload_restore_pending') is not token:
            return
        self._reload_restore_pending = None
        self._is_reloading = False
        snapshot = self._reload_layout_snapshot
        editor = self.topology_editor
        # Reconcile from the accepted snapshot, never from unaccepted edits.
        editor.state.draft = DraftTopology(snapshot.server_id, snapshot.machines)
        self._reconcile_ready_topology_draft(source)
        self._set_topology_action_mode('apply')
        self._reload_auto_applying = True
        editor._apply()  # Same rescan, validation, highlights and transaction as a click.

    def _reveal_reload_layout_failure(self):
        if self.__dict__.get('_reload_auto_applying', False):
            self._reload_auto_applying = False
            self._is_reloading = False
            self.set_daemon_mode(False)

    def _on_disconnect_notice(self, data):
        reason = data.get('reason', '')
        if reason == 'reload_connection' or self.__dict__.get('_is_reloading', False):
            logger.info("[GUI] Pre-disconnect notice received during connection reload. Maintaining window visibility.")
            return
        if reason in {'server_stopping', 'client_disconnecting'}:
            session_id = data.get("session_id")
            if session_id is not None:
                self._intentional_disconnect_ids().add(session_id)
            if reason == 'server_stopping':
                self._expected_server_stop = True
                self.after(0, self._cancel_client_auto_reconnect)
            elif reason == 'client_disconnecting':
                self.after(0, self._clear_auto_restore_topology)
            logger.info(
                "[GUI] Intentional peer shutdown notice received (%s). "
                "Clearing connection toasts.",
                reason,
            )
            self.after(0, self._hide_connection_toasts)
        logger.info("[GUI] Pre-disconnect notice received from peer. Restoring window visibility.")
        self.ensure_visible()

    def _approve_fingerprint(self, fingerprint, peer):
        return self.pairing_approval.request(fingerprint, peer)

    def clear_client_trust(self):
        try:
            host = self.client_ip_entry.get().strip()
            port = int(self.client_port_entry.get())
            display_map = self.__dict__.get("_saved_server_display_map") or {}
            record = display_map.get(host)
            if record is None and host:
                prefs = self.__dict__.get("preferences")
                if prefs is not None and hasattr(prefs, "find_saved_machine"):
                    record = (
                        prefs.find_saved_machine("server", name=host)
                        or prefs.find_saved_machine("server", mac=host)
                    )
            store = self.client.trust_store if self.client else None
            if store is None:
                store = _resolve("PeerTrustStore")()
            cleared = False
            if record is not None and record.get("mac"):
                try:
                    cleared = store.clear(store.mac_peer_id(record["mac"], port)) or cleared
                except ValueError:
                    pass
            if host and (record is None or host != record.get("name")):
                try:
                    cleared = store.clear(store.peer_id(host, port)) or cleared
                except ValueError:
                    pass
                from app.machine_network import mac_for_ipv4
                direct_mac = _resolve("normalize_mac")(host)
                if direct_mac is not None:
                    try:
                        cleared = store.clear(store.mac_peer_id(direct_mac, port)) or cleared
                    except ValueError:
                        pass
                else:
                    observed_mac = mac_for_ipv4(host)
                    if observed_mac is not None:
                        cleared = store.clear(store.mac_peer_id(observed_mac, port)) or cleared
            message = "Saved identity cleared. Connect again to re-pair." if cleared else "No saved identity existed for this server."
            self._set_status(message, "orange", error_code=OK)
        except Exception as error:
            self._set_status(
                public_error_message(error, "could not clear saved identity"),
                "red",
                error_code=PAIRING_IDENTITY_CLEAR_FAILED,
            )

    def _on_client_disconnected_event(self, source, data):
        self.after(
            0,
            lambda: self._finish_client_disconnect(source, data),
        )

    def _finish_client_disconnect(self, source, data=None):
        if self.client is not source:
            return
        data = data or {}
        session_id = data.get("session_id")
        intentional_disconnect = bool(
            self.__dict__.get("_expected_server_stop", False)
            or (
                session_id is not None
                and session_id in self._intentional_disconnect_ids()
            )
        )
        self._expected_server_stop = False
        if session_id is not None:
            self._intentional_disconnect_ids().discard(session_id)
        if (
            not intentional_disconnect
            and not self.__dict__.get("_is_reloading", False)
            and not self.__dict__.get("_close_started", False)
            and self.__dict__.get("_client_auto_reconnect_target") is not None
        ):
            self.disconnect_client(target_client=source, _preserve_auto_reconnect=True)
            target = self._client_auto_reconnect_target
            mac_text = target.get("mac")
            self._set_client_resolved_ip_hint(f"MAC: {mac_text}" if mac_text else "")
            self.client_connect_btn.pack_forget()
            self.client_disconnect_btn.pack(side="left", padx=4)
            self._update_swap_buttons()
            self._set_status(
                f"Status: Connection lost. Reconnecting to {target.get('name') or 'Server'}...",
                "orange",
                error_code=OK,
            )
            self._schedule_client_auto_reconnect()
            return
        self.disconnect_client(target_client=source)
        if not intentional_disconnect:
            self._show_client_disconnect_warning("Server")
        self.ensure_visible()

    def _on_transfer_status(self, status):
        # Tk.after itself waits for the GUI thread. A disconnect callback must
        # never wait for that thread while Stop Server joins network workers.
        if not self.__dict__.get('_close_started', False):
            pending = self.__dict__.setdefault('_transfer_status_queue', queue.SimpleQueue())
            pending.put(status)

    def _drain_transfer_status(self):
        if self.__dict__.get('_close_started', False):
            return
        pending = self.__dict__.get('_transfer_status_queue')
        latest = {}
        if pending is not None:
            for _ in range(1000):
                try:
                    status = pending.get_nowait()
                except queue.Empty:
                    break
                latest.pop(status.job_id, None)
                latest[status.job_id] = status
        for status in latest.values():
            self.transfer_toast.show(status)
        self.after(50, self._drain_transfer_status)

    def _cancel_transfer(self, job_id):
        for endpoint in (self.server, self.client):
            if endpoint is not None and endpoint.transfer_controller.status(job_id):
                cancel = endpoint.cancel_transfer
                def work():
                    try:
                        cancel(job_id)
                    except Exception as error:
                        logger.warning('Transfer cancellation failed (%s)', error_name(error))
                threading.Thread(target=work, name='transfer-cancel', daemon=True).start()
                return True
        return False

    def _cancel_after_timer(self, attr_name):
        timer = self.__dict__.get(attr_name)
        setattr(self, attr_name, None)
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass

    def _update_swap_buttons(self):
        swapping = bool(self.__dict__.get("_role_swap_in_progress", False))
        server = self.__dict__.get("server")
        server_swap = self.__dict__.get("server_swap_btn")
        if server_swap is not None:
            show_server_swap = False
            if not swapping and server is not None:
                one_to_one = getattr(server, "one_to_one_session", None)
                show_server_swap = callable(one_to_one) and one_to_one() is not None
            if show_server_swap:
                server_swap.configure(state="normal")
                server_swap.pack(side="left", padx=4)
            else:
                server_swap.pack_forget()
        client = self.__dict__.get("client")
        client_swap = self.__dict__.get("client_swap_btn")
        if client_swap is not None:
            show_client_swap = (
                not swapping
                and client is not None
                and bool(getattr(client, "control_connected", False))
                and bool(getattr(client, "role_swap_available", False))
            )
            if show_client_swap:
                client_swap.configure(state="normal")
                client_swap.pack(side="left", padx=4)
            else:
                client_swap.pack_forget()
        self._update_configure_buttons()

    def _cancel_role_swap(self):
        self._cancel_after_timer("_pending_role_swap_wait_timer")
        self._cancel_after_timer("_pending_role_swap_client_retry_timer")
        self._cancel_after_timer("_pending_client_swap_request_timer")
        self._role_swap_in_progress = False
        self._awaiting_client_swap_prepare = False
        self._role_swap_token = None
        self._pending_role_swap_layout = None
        self._swap_auto_applying = False
        self._role_swap_cn_id = None
        self._active_swap_client_target = None
        self._update_swap_buttons()

    def _build_role_swap_layout_payload(self, session):
        editor = self.__dict__.get("topology_editor")
        if editor is None:
            return None
        state = getattr(editor, "state", None)
        if state is None:
            return None
        server = self.__dict__.get("server")
        peer_id = session.peer_identity
        active = getattr(state, "active", None)
        if (
            active is not None
            and not getattr(server, "routing_suspended", False)
            and len(active.machines) == 2
            and {m.group.machine_id for m in active.machines} == {active.server_id, peer_id}
        ):
            try:
                plan = _resolve("build_swap_layout_plan")(active, new_server_id=peer_id, auto_apply=True)
                return _resolve("swap_layout_plan_to_message")(plan)
            except ValueError:
                pass
        draft = getattr(state, "draft", None)
        if (
            draft is not None
            and len(draft.machines) == 2
            and {m.group.machine_id for m in draft.machines} == {draft.server_id, peer_id}
        ):
            try:
                plan = _resolve("build_swap_layout_plan")(draft, new_server_id=peer_id, auto_apply=False)
                return _resolve("swap_layout_plan_to_message")(plan)
            except ValueError:
                pass
        return None

    def swap_roles(self):
        if self.__dict__.get("_role_swap_in_progress", False):
            return False
        server = self.__dict__.get("server")
        if server is not None:
            one_to_one = getattr(server, "one_to_one_session", None)
            sole = one_to_one() if callable(one_to_one) else None
            if sole is None:
                self._set_status(
                    "Status: Swap requires exactly one connected Client.",
                    "orange",
                    error_code=ROLE_SWAP_UNAVAILABLE,
                )
                return False
            return self._begin_server_role_swap(server, sole)
        client = self.__dict__.get("client")
        if client is not None:
            if (
                not getattr(client, "control_connected", False)
                or not bool(getattr(client, "role_swap_available", False))
            ):
                self._set_status(
                    "Status: Swap is only available in a 1-to-1 connection.",
                    "orange",
                    error_code=ROLE_SWAP_UNAVAILABLE,
                )
                return False
            token = uuid.uuid4().hex
            self._role_swap_in_progress = True
            self._awaiting_client_swap_prepare = True
            self._role_swap_token = token
            self._update_swap_buttons()
            self._set_status(
                "Status: Requesting role swap...",
                "orange",
                error_code=OK,
            )
            if not client.request_role_swap():
                self._cancel_role_swap()
                self._set_status(
                    "Status: Could not request role swap.",
                    "orange",
                    error_code=ROLE_SWAP_FAILED,
                )
                return False
            self._cancel_after_timer("_pending_client_swap_request_timer")
            self._pending_client_swap_request_timer = self.after(
                5000,
                lambda s=client, t=token: self._expire_client_swap_request(s, t),
            )
            return True
        self._set_status(
            "Status: Connect to one machine before swapping roles.",
            "orange",
            error_code=ROLE_SWAP_UNAVAILABLE,
        )
        return False

    def _on_server_swap_availability_changed(self, source):
        if self.server is source:
            self._update_swap_buttons()

    def _on_server_role_swap_requested(self, source, session_id):
        if self.server is not source:
            return False
        if self.__dict__.get("_role_swap_in_progress", False):
            source.control_network.send_message(
                {"type": "role_swap_rejected", "reason": "busy"},
                session_id=session_id,
            )
            return False
        sole = source.one_to_one_session()
        if sole is None or sole.session_id != session_id:
            source.control_network.send_message(
                {"type": "role_swap_rejected", "reason": "not_one_to_one"},
                session_id=session_id,
            )
            return False
        return self._begin_server_role_swap(source, sole)

    def _on_client_swap_availability_changed(self, source):
        if self.client is source:
            self._update_swap_buttons()

    def _load_local_identity(self):
        return _resolve("load_identity")()

    def _peer_trust_store(self):
        return _resolve("PeerTrustStore")()

    def _handle_client_role_swap_prepare(self, source, _prepared):
        if self.client is not source or self.__dict__.get("_close_started", False):
            return {"accepted": False, "reason": "cancelled"}
        if (
            self.__dict__.get("_role_swap_in_progress", False)
            and not self.__dict__.get("_awaiting_client_swap_prepare", False)
        ):
            return {"accepted": False, "reason": "busy"}
        port = self.__dict__.get("_configured_server_port")
        if type(port) is not int or not (1 <= port <= 65533):
            port = getattr(source, "port", None)
        if type(port) is not int or not (1 <= port <= 65533):
            return {"accepted": False, "reason": "invalid_port"}
        password = getattr(source, "password", "")
        if (
            not password
            and getattr(source, "configured_network", None) is None
            and not (isinstance(_prepared, dict) and _prepared.get("swap_secret"))
        ):
            return {"accepted": False, "reason": "no_password"}
        try:
            fingerprint = self._load_local_identity().fingerprint
        except Exception as error:
            logger.error("Could not load identity for role swap (%s)", error_name(error))
            return {"accepted": False, "reason": "cancelled"}
        local_mac = None
        control = getattr(source, "control_network", None)
        sock = getattr(control, "sock", None) if control is not None else None
        if sock is not None:
            try:
                local_ip = sock.getsockname()[0]
                if _resolve("is_lan_ipv4")(local_ip):
                    local_mac = _resolve("local_mac_for_ip")(local_ip)
            except OSError:
                local_mac = None
        return {
            "accepted": True,
            "server_port": port,
            "server_fingerprint": fingerprint,
            "server_mac_address": local_mac,
        }

    def _on_client_role_swap_aborted(self, source, reason):
        if self.client is not source:
            return
        self._cancel_role_swap()
        self._set_status(
            f"Status: Role swap cancelled ({reason}).",
            "orange",
            error_code=ROLE_SWAP_FAILED,
        )
        self.ensure_visible()

    def _on_client_role_swap_rejected(self, source, reason):
        if self.client is not source:
            return
        self._cancel_role_swap()
        self._set_status(
            f"Status: Role swap unavailable ({reason}).",
            "orange",
            error_code=ROLE_SWAP_UNAVAILABLE,
        )
        self._update_swap_buttons()

    def _expire_client_swap_request(self, source, token):
        if self.client is not source or self.__dict__.get("_role_swap_token") != token:
            return
        self._cancel_role_swap()
        self._set_status(
            "Status: Role swap request timed out.",
            "orange",
            error_code=ROLE_SWAP_FAILED,
        )

    def _expire_server_swap_wait(self, token):
        if self.__dict__.get("_role_swap_token") != token:
            return
        self._cancel_role_swap()
        self._set_status(
            "Status: Swapped to Server, but peer did not reconnect in time.",
            "orange",
            error_code=ROLE_SWAP_FAILED,
        )
        self.ensure_visible()

    def _begin_server_role_swap(self, source, session):
        if self.server is not source or self.__dict__.get("_role_swap_in_progress", False):
            return False
        sole = source.one_to_one_session()
        if sole is None or sole.session_id != session.session_id:
            return False
        self._close_remote_view(recreate_overlay=True)
        token = uuid.uuid4().hex
        prev_cn_id = self.__dict__.get("_cn_active_network_id")
        if not prev_cn_id:
            matched = self._current_configured_network_match()
            prev_cn_id = matched.network_id if matched is not None else None
        self._role_swap_cn_id = prev_cn_id
        self._role_swap_in_progress = True
        self._role_swap_token = token
        self._update_swap_buttons()
        self._set_status("Status: Swapping roles...", "orange", error_code=OK)

        layout_payload = self._build_role_swap_layout_payload(session)
        peer_ip = session.peer_address
        peer_mac = session.peer_mac
        peer_name = session.windows_name or session.label or "peer"
        peer_id = session.peer_identity
        password = getattr(getattr(source, "session_registry", None), "_password", None)
        if not password and "server_password_entry" in self.__dict__:
            try:
                password = self.server_password_entry.get()
            except Exception:
                password = ""
        ephemeral_swap_secret = None
        if not password and getattr(session, "auth_method", "password") == "configured_network":
            ephemeral_swap_secret = secrets.token_urlsafe(32)
            password = ephemeral_swap_secret

        trust_store = self._peer_trust_store()

        def validate_accept(accept):
            try:
                return _resolve("verify_swap_peer_trust")(
                    trust_store,
                    host=peer_ip,
                    port=accept["server_port"],
                    expected_fingerprint=accept["server_fingerprint"],
                    mac=accept.get("server_mac_address") or peer_mac,
                )
            except Exception as error:
                logger.warning("Role swap trust pre-check failed (%s)", error_name(error))
                return False

        started = source.initiate_role_swap(
            session_id=session.session_id,
            layout_payload=layout_payload,
            validate_accept=validate_accept,
            ephemeral_swap_secret=ephemeral_swap_secret,
            on_complete=lambda outcome: self.after(
                0,
                lambda: self._finish_server_role_swap(
                    source,
                    token,
                    peer_ip,
                    peer_mac,
                    peer_name,
                    peer_id,
                    password,
                    outcome,
                ),
            ),
        )
        if not started:
            self._cancel_role_swap()
            remote_choice = self.__dict__.get("remote_mode_var")
            if (
                remote_choice is not None
                and bool(remote_choice.get())
                and self.__dict__.get("remote_view") is None
            ):
                self._on_remote_mode_toggled()
            self._set_status(
                "Status: Role swap is currently unavailable.",
                "orange",
                error_code=ROLE_SWAP_UNAVAILABLE,
            )
            return False
        return True

    def _finish_server_role_swap(
        self,
        source,
        token,
        peer_ip,
        peer_mac,
        peer_name,
        peer_id,
        password,
        outcome,
    ):
        if self.__dict__.get("_role_swap_token") != token:
            return
        if not outcome.committed:
            self._cancel_role_swap()
            if self.server is source:
                remote_choice = self.__dict__.get("remote_mode_var")
                if (
                    remote_choice is not None
                    and bool(remote_choice.get())
                    and self.__dict__.get("remote_view") is None
                ):
                    self._on_remote_mode_toggled()
                reason = outcome.reason or "cancelled"
                self._set_status(
                    f"Status: Role swap cancelled ({reason}).",
                    "orange",
                    error_code=ROLE_SWAP_FAILED,
                )
                self.ensure_visible()
            return

        accept = outcome.accept
        target_port = accept["server_port"]
        target_fp = accept["server_fingerprint"]
        target_mac = accept.get("server_mac_address") or peer_mac
        target_name = accept.get("server_windows_name") or peer_name
        target_id = accept.get("server_machine_id") or peer_id

        self._stop_server_for_role_swap(source)
        tabview = self.__dict__.get("tabview")
        if tabview is not None:
            restore_saved_role(tabview, "client")
        ip_entry = self.__dict__.get("client_ip_entry")
        if ip_entry is not None:
            ip_entry.set(target_name or target_mac or peer_ip or "")
        port_entry = self.__dict__.get("client_port_entry")
        if port_entry is not None:
            port_entry.delete(0, "end")
            port_entry.insert(0, str(target_port))
        self._set_client_resolved_ip_hint(f"MAC: {target_mac}" if target_mac else "")

        self._active_swap_client_target = {
            "token": token,
            "direct_ip": peer_ip,
            "mac": target_mac,
            "name": target_name,
            "machine_id": target_id,
            "port": target_port,
            "password": password,
            "fingerprint": target_fp,
            "attempt": 0,
            "deadline": time.monotonic() + 12.0,
        }
        self._set_status(
            f"Status: Swapped to Client. Connecting to {target_name}...",
            "orange",
            error_code=OK,
        )
        self._attempt_swap_client_connect(token)

    def _attempt_swap_client_connect(self, token):
        self._pending_role_swap_client_retry_timer = None
        if (
            self.__dict__.get("_close_started", False)
            or self.__dict__.get("_role_swap_token") != token
        ):
            return
        target = self.__dict__.get("_active_swap_client_target")
        if target is None:
            return
        attempt = target["attempt"]
        target["attempt"] = attempt + 1
        has_identity = bool(target.get("mac") or target.get("machine_id"))
        saved_record = (
            {
                "role": "server",
                "mac": target.get("mac"),
                "name": target.get("name"),
                "port": target["port"],
                "machine_id": target.get("machine_id"),
            }
            if has_identity
            else None
        )
        direct_ip = (
            target.get("direct_ip")
            if target.get("direct_ip") and (attempt < 4 or not has_identity)
            else None
        )
        self._start_client_connection(
            target_text=target.get("name") or target.get("direct_ip") or "",
            port=target["port"],
            password=target["password"],
            saved_record=saved_record,
            direct_ip=direct_ip,
            preapproved_fingerprint=target["fingerprint"],
            role_swap_connect=True,
        )

    def _execute_client_to_server_swap(self, source, pending):
        if self.client is not source or self.__dict__.get("_close_started", False):
            return
        self._cancel_after_timer("_pending_client_swap_request_timer")
        self._awaiting_client_swap_prepare = False
        target_port = pending["server_port"]
        password = pending["password"]
        layout_plan = pending.get("layout_plan")
        peer_id = pending.get("peer_machine_id")
        peer_name = pending.get("peer_windows_name") or "peer"
        self._disconnect_client_for_role_swap(source)

        tabview = self.__dict__.get("tabview")
        if tabview is not None:
            restore_saved_role(tabview, "server")
        port_entry = self.__dict__.get("server_port_entry")
        if port_entry is not None:
            port_entry.delete(0, "end")
            port_entry.insert(0, str(target_port))
        self._configured_server_port = target_port

        token = uuid.uuid4().hex
        prev_cn_id = self.__dict__.get("_cn_active_network_id")
        if not prev_cn_id:
            cn_obj = getattr(source, "configured_network", None)
            prev_cn_id = cn_obj.network_id if cn_obj is not None else None
        if not prev_cn_id:
            matched = self._current_configured_network_match()
            prev_cn_id = matched.network_id if matched is not None else None
        self._role_swap_cn_id = prev_cn_id
        if prev_cn_id:
            self._cn_active_network_id = prev_cn_id
        self._role_swap_in_progress = True
        self._role_swap_token = token
        self._pending_role_swap_layout = {
            "layout_plan": layout_plan,
            "expected_client_id": peer_id,
            "expected_client_name": peer_name,
            "token": token,
        }
        self._update_swap_buttons()

        onboarding = self.__dict__.get("firewall_onboarding")
        self._firewall_start_warning = None
        if onboarding is not None:
            try:
                onboarding.refresh(target_port)
                if hasattr(self, "_render_firewall_inspection"):
                    self._render_firewall_inspection(onboarding.inspection)
                if onboarding.inspection.state is FirewallState.DEVELOPMENT:
                    self._firewall_start_warning = "Development firewall rule targets Python."
                elif onboarding.inspection.state is FirewallState.PUBLIC_ONLY:
                    self._firewall_start_warning = (
                        "Public Wi-Fi detected: use a Configured Network or strong password on shared networks."
                    )
                elif onboarding.inspection.state is not FirewallState.READY:
                    self._firewall_start_warning = "Firewall setup was skipped; remote connections may be blocked."
            except Exception:
                self._firewall_start_warning = None

        self._set_status(
            f"Status: Swapping to Server on port {target_port}...",
            "orange",
            error_code=OK,
        )
        self._start_server_after_firewall(
            target_port,
            password,
            role_swap_token=token,
            bind_retry_deadline=time.monotonic() + 4.0,
        )

    def on_close(self):
        if self.__dict__.get("_close_started", False):
            return
        self._close_started = True
        self._cancel_prewarm_timer()
        self._cancel_after_timer("_cn_init_timer")
        self._cancel_cn_auto_connect()
        self._stop_show_window_listener()
        self._stop_idle_cn_presence()
        self._stop_cursor_spinner()
        self._hide_layout_flash()
        self._cancel_role_swap()
        self._cancel_client_auto_reconnect()
        self._clear_auto_restore_topology()
        self._close_remote_view()
        self.pairing_approval.shutdown()
        monitor = self.__dict__.get('global_hotkey_monitor')
        if monitor is not None:
            try:
                monitor.stop()
            except Exception:
                pass
        if self.overlay:
            self.hide_overlay()
        self._stop_server_display_monitor()
        try:
            self._hide_connection_toasts()
        except Exception:
            pass
        if self.server:
            server, self.server = self.server, None
            registry = getattr(server, "session_registry", None)
            if registry is not None:
                try:
                    self._intentional_disconnect_ids().update(
                        session.session_id
                        for session in registry.active_sessions()
                    )
                except Exception:
                    pass
            if getattr(server, 'control_connected', False) and getattr(server, 'control_network', None):
                try:
                    self._notify_ready_clients(
                        server,
                        {
                            'type': 'disconnect_notice',
                            'reason': 'server_stopping',
                        },
                    )
                    time.sleep(0.05)
                except Exception:
                    pass
            server.stop()
        if self.client:
            client, self.client = self.client, None
            if getattr(client, 'control_connected', False) and getattr(client, 'control_network', None):
                try:
                    client.control_network.send_message(
                        {'type': 'disconnect_notice', 'reason': 'client_disconnecting'}
                    )
                    time.sleep(0.05)
                except Exception:
                    pass
            client.disconnect()
        try:
            release_running_marker(self.__dict__.pop("_running_marker", None))
        except Exception:
            pass
        self.destroy()

    def _get_cn_store(self):
        store = self.__dict__.get("_cn_store")
        if store is None:
            store = _resolve("ConfiguredNetworkStore")()
            self._cn_store = store
        return store

    def _current_configured_network_match(self):
        try:
            store = self._get_cn_store()
            local_id = windows_machine_id()
            server = self.__dict__.get("server")
            if server is not None:
                registry = getattr(server, "session_registry", None)
                sessions = tuple(registry.ready_sessions()) if registry is not None else ()
                if not sessions:
                    return None
                peer_ids = [item.peer_identity for item in sessions]
                port = getattr(getattr(server, "control_network", None), "port", None)
                return store.find_matching_network(local_id, peer_ids, port=port)
            client = self.__dict__.get("client")
            if client is not None and getattr(client, "control_connected", False):
                cn = getattr(client, "configured_network", None)
                if cn is not None:
                    return cn
                info = getattr(getattr(client, "control_network", None), "session_info", None) or {}
                if info.get("network_id"):
                    found = store.find_network(info["network_id"])
                    if found is not None:
                        return found
                server_id = info.get("server_machine_id")
                port = getattr(client, "port", None)
                if server_id:
                    return store.find_matching_network(local_id, [server_id], port=port)
        except Exception:
            return None
        return None

    def _update_configure_buttons(self):
        swapping = bool(self.__dict__.get("_role_swap_in_progress", False))
        configuring = bool(self.__dict__.get("_cn_configure_in_progress", False))
        server = self.__dict__.get("server")
        server_btn = self.__dict__.get("server_configure_btn")
        if server_btn is not None:
            show_server = False
            if not swapping and server is not None:
                registry = getattr(server, "session_registry", None)
                show_server = bool(registry is not None and registry.ready_sessions())
            if show_server:
                matched = self._current_configured_network_match()
                if matched is not None:
                    server_btn.configure(text="✓ Configured", state="disabled")
                else:
                    server_btn.configure(text="Configure Network", state="disabled" if configuring else "normal")
                server_btn.pack(side="left", padx=4)
            else:
                server_btn.pack_forget()
        client = self.__dict__.get("client")
        client_btn = self.__dict__.get("client_configure_btn")
        if client_btn is not None:
            show_client = (
                not swapping
                and client is not None
                and bool(getattr(client, "control_connected", False))
            )
            if show_client:
                matched = self._current_configured_network_match()
                if matched is not None:
                    client_btn.configure(text="✓ Configured", state="disabled")
                else:
                    client_btn.configure(text="Configure Network", state="disabled" if configuring else "normal")
                client_btn.pack(side="left", padx=4)
            else:
                client_btn.pack_forget()

    def _auto_enable_configured_startup(self):
        try:
            startup_fn = _resolve("installed_startup")
            mode = startup_fn("read")
            if mode == "manual":
                startup_fn("configured")
            elif mode == "configured":
                self._ensure_background_watcher()
        except Exception:
            pass

    def configure_network(self):
        if self.__dict__.get("_cn_configure_in_progress", False):
            return False
        server = self.__dict__.get("server")
        if server is not None:
            registry = getattr(server, "session_registry", None)
            sessions = tuple(registry.ready_sessions()) if registry is not None else ()
            if not sessions:
                self._set_status(
                    "Status: Connect at least one Client before configuring a network.",
                    "orange",
                    error_code=CONFIGURED_NETWORK_FAILED,
                )
                return False
            self._cn_configure_in_progress = True
            self._update_configure_buttons()
            self._set_status("Status: Configuring network keys...", "orange", error_code=OK)
            logger.info("Configure Network started on Server (%d ready Client(s)).", len(sessions))
            editor = self.__dict__.get("topology_editor")
            topology_obj = None
            if editor is not None:
                state = getattr(editor, "state", None)
                active = getattr(state, "active", None)
                draft = getattr(state, "draft", None)
                if active is not None and len(active.machines) >= 2:
                    topology_obj = active
                elif draft is not None and len(draft.machines) >= 2 and draft.validate().is_valid:
                    topology_obj = draft
            matched = self._current_configured_network_match()
            started = server.enroll_configured_network(
                topology_dict=topology_obj,
                store=self._get_cn_store(),
                existing_network_id=matched.network_id if matched is not None else None,
                on_complete=lambda ok, net, err: self.after(
                    0,
                    lambda: self._on_server_configured_network_complete(server, ok, net, err),
                ),
            )
            if not started:
                self._cn_configure_in_progress = False
                self._update_configure_buttons()
            return bool(started)
        client = self.__dict__.get("client")
        if client is not None and getattr(client, "control_connected", False):
            self._cn_configure_in_progress = True
            self._update_configure_buttons()
            self._set_status("Status: Requesting network configuration from Server...", "orange", error_code=OK)
            logger.info("Configure Network requested from Client.")
            sent = client.request_configured_network()
            if not sent:
                self._cn_configure_in_progress = False
                self._update_configure_buttons()
                self._set_status(
                    "Status: Could not request configured network setup.",
                    "red",
                    error_code=CONFIGURED_NETWORK_FAILED,
                )
            return bool(sent)
        self._set_status(
            "Status: Connect first before configuring a network.",
            "orange",
            error_code=CONFIGURED_NETWORK_FAILED,
        )
        return False

    def _on_peer_ip_blocked(self, source, ip):
        if self.server is not source:
            return
        self._set_status(
            f"Status: Blocked {ip} temporarily after repeated failed connection attempts.",
            "orange",
            error_code=OK,
        )

    def _on_server_configured_network_request(self, source, _session_id, network_name=None):
        if self.server is not source or self.__dict__.get("_cn_configure_in_progress", False):
            return
        self._cn_configure_in_progress = True
        self._update_configure_buttons()
        self._set_status("Status: Client requested network configuration...", "orange", error_code=OK)
        logger.info("Configure Network requested by a Client; enrolling.")
        editor = self.__dict__.get("topology_editor")
        topology_obj = None
        if editor is not None:
            state = getattr(editor, "state", None)
            active = getattr(state, "active", None)
            draft = getattr(state, "draft", None)
            if active is not None and len(active.machines) >= 2:
                topology_obj = active
            elif draft is not None and len(draft.machines) >= 2 and draft.validate().is_valid:
                topology_obj = draft
        matched = self._current_configured_network_match()
        source.enroll_configured_network(
            network_name=network_name,
            topology_dict=topology_obj,
            store=self._get_cn_store(),
            existing_network_id=matched.network_id if matched is not None else None,
            on_complete=lambda ok, net, err: self.after(
                0,
                lambda: self._on_server_configured_network_complete(source, ok, net, err),
            ),
        )

    def _on_server_configured_network_complete(self, source, success, network, error_msg):
        if self.server is not source:
            return
        self._cn_configure_in_progress = False
        if success and network is not None:
            logger.info(
                "Configured network saved on Server (name=%r, members=%d).",
                network.name,
                len(network.members),
            )
            self._cn_active_network_id = network.network_id
            try:
                self._get_cn_store().clear_manual_disconnect(network.network_id)
            except Exception:
                pass
            self._auto_enable_configured_startup()
            self._update_configure_buttons()
            self._set_status(
                f'Status: Configured network "{network.name}" saved (key {network.short_fingerprint()}). '
                'Auto-connect enabled on any Wi-Fi or LAN.',
                "green",
                error_code=OK,
            )
            editor = self.__dict__.get("topology_editor")
            if editor is not None and hasattr(editor, "apply_current_draft"):
                state = getattr(editor, "state", None)
                draft = getattr(state, "draft", None)
                active = getattr(state, "active", None)
                needs_apply = (
                    draft is not None
                    and len(draft.machines) >= 2
                    and (
                        active is None
                        or len(active.machines) < 2
                        or getattr(state, "has_unapplied_changes", False)
                    )
                )
                if needs_apply and draft.validate().is_valid:
                    logger.info("Auto-applying topology layout after Configure Network.")
                    self._cn_auto_applying = True
                    editor.apply_current_draft()
            return
        self._update_configure_buttons()
        logger.warning("Configure Network failed on Server: %s", error_msg or "unknown error")
        self._set_status(
            f"Status: Could not configure network.\n{error_msg or 'Try again.'}",
            "red",
            error_code=CONFIGURED_NETWORK_FAILED,
        )

    @staticmethod
    def _primary_display_id(group):
        if group is None:
            return None
        for display in getattr(group, "displays", ()):
            if getattr(display, "enabled", False) and getattr(display, "primary", False):
                return display.display_id
        for display in getattr(group, "displays", ()):
            if getattr(display, "enabled", False):
                return display.display_id
        return None

    def _local_primary_work_rect(self):
        try:
            group = WindowsDisplayDiscovery().discover(
                windows_machine_id(),
                socket.gethostname(),
            )
            primary = next(
                (display for display in group.displays if display.enabled and display.primary),
                next((display for display in group.displays if display.enabled), None),
            )
            if primary is not None:
                rect = primary.work_rect or primary.rect
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass
        try:
            width = int(self.winfo_screenwidth())
            height = int(self.winfo_screenheight())
            if width > 0 and height > 0:
                return (0, 0, width, height)
        except Exception:
            pass
        return (0, 0, 1920, 1080)

    def _start_cursor_spinner(self):
        if self.__dict__.get("_close_started", False):
            return False
        spinner = self.__dict__.get("_cursor_spinner_overlay")
        if spinner is None:
            try:
                spinner = _resolve("CursorSpinnerOverlay")(self)
                self._cursor_spinner_overlay = spinner
            except Exception:
                return False
        return bool(spinner.start())

    def _stop_cursor_spinner(self):
        spinner = self.__dict__.get("_cursor_spinner_overlay")
        if spinner is not None:
            try:
                spinner.stop()
            except Exception:
                pass

    def _hide_layout_flash(self):
        overlay = self.__dict__.get("_layout_flash_overlay")
        if overlay is not None:
            try:
                overlay.hide()
            except Exception:
                pass

    def _flash_layout_banner(self, cells, active_display_key, *, duration_ms=None):
        if not cells:
            return False
        overlay = self.__dict__.get("_layout_flash_overlay")
        if overlay is None:
            overlay = _resolve("LayoutFlashOverlay")(self)
            self._layout_flash_overlay = overlay
        try:
            return bool(
                overlay.flash(
                    cells,
                    active_display_key,
                    self._local_primary_work_rect(),
                    duration_ms=duration_ms,
                )
            )
        except Exception as error:
            logger.debug("Could not display layout flash overlay (%s)", error_name(error))
            return False

    def _on_client_topology_applied(self, source, data):
        if self.client is not source:
            return
        def _apply():
            if self.client is not source:
                return
            toast = self.__dict__.get("topology_toast")
            if toast is not None:
                toast.hide()
            flash = data.get("layout_flash") if isinstance(data, dict) else None
            if isinstance(flash, dict):
                parsed = _resolve("parse_layout_flash_cells")(flash.get("cells"))
                if parsed:
                    self._cn_auto_connecting = False
                    display_group = getattr(source, "display_group", None)
                    primary_id = self._primary_display_id(display_group)
                    machine_id = getattr(source, "machine_id", None)
                    active_key = (
                        (machine_id, primary_id)
                        if machine_id is not None and primary_id is not None
                        else None
                    )
                    duration_ms = flash.get("duration_ms")
                    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or not (500 <= duration_ms <= 15000):
                        duration_ms = _resolve("LAYOUT_FLASH_DURATION_MS")
                    self._flash_layout_banner(parsed, active_key, duration_ms=duration_ms)
        self.after(0, _apply)

    def _auto_update_configured_network(
        self,
        source,
        candidate,
        *,
        swap_auto_applying=False,
        cn_auto_applying=False,
    ):
        del swap_auto_applying
        if cn_auto_applying:
            return False
        registry = getattr(source, "session_registry", None)
        ready_sessions_fn = getattr(registry, "ready_sessions", None)
        ready_sessions = tuple(ready_sessions_fn()) if callable(ready_sessions_fn) else ()
        cn_id = (
            self.__dict__.get("_cn_active_network_id")
            or getattr(source, "configured_network_id", None)
            or self.__dict__.get("_role_swap_cn_id")
        )
        if not cn_id and not ready_sessions:
            return False
        store = self._get_cn_store()
        existing = None
        if cn_id:
            try:
                existing = store.find_network(cn_id)
            except Exception:
                return False
            if existing is None:
                self._stop_cursor_spinner()
                self._cn_active_network_id = None
                return False
        if existing is None:
            existing = self._current_configured_network_match()
        if existing is None and ready_sessions:
            try:
                port = getattr(getattr(source, "control_network", None), "port", None)
                server_id = getattr(source, "server_machine_id", None) or windows_machine_id()
                existing = store.find_subset_network(
                    server_id,
                    [session.peer_identity for session in ready_sessions],
                    port=port,
                )
            except Exception:
                existing = None
        if existing is None:
            return False
        ready_ids = {session.peer_identity for session in ready_sessions}
        has_new_member = bool(ready_ids - existing.member_id_set()) and (1 + len(ready_ids) <= 3)
        server_id = getattr(source, "server_machine_id", None) or windows_machine_id()
        role_changed = existing.server_member().machine_id != server_id
        if role_changed or has_new_member:
            if self.__dict__.get("_cn_configure_in_progress", False):
                return False
            enroll_fn = getattr(source, "enroll_configured_network", None)
            if not callable(enroll_fn):
                return False
            try:
                return bool(
                    enroll_fn(
                        topology_dict=candidate,
                        store=store,
                        existing_network_id=existing.network_id,
                        preserve_network_key=not has_new_member,
                        silent=True,
                        on_complete=lambda ok, net, err: self.after(
                            0,
                            lambda: self._on_server_configured_network_auto_updated(source, ok, net, err),
                        ),
                    )
                )
            except Exception as error:
                logger.debug("Could not auto-update configured network (%s)", error_name(error))
                return False
        sync_fn = getattr(source, "sync_configured_network_topology", None)
        if callable(sync_fn):
            try:
                return bool(sync_fn(existing.network_id, candidate, store=store))
            except Exception as error:
                logger.debug("Could not sync configured network topology (%s)", error_name(error))
                return False
        try:
            return bool(store.update_topology(existing.network_id, candidate))
        except Exception as error:
            logger.debug("Could not persist configured network topology (%s)", error_name(error))
            return False

    def _on_server_configured_network_auto_updated(self, source, success, network, _error_msg):
        if self.server is not source:
            return
        if success and network is not None:
            self._cn_active_network_id = network.network_id
            self._update_configure_buttons()

    def _on_cn_networks_changed(self):
        active_id = self.__dict__.get("_cn_active_network_id")
        if active_id:
            try:
                if self._get_cn_store().find_network(active_id) is None:
                    self._stop_cursor_spinner()
                    self._cn_active_network_id = None
                    server = self.__dict__.get("server")
                    if server is not None and getattr(server, "configured_network_id", None) == active_id:
                        server.configured_network_id = None
                    client = self.__dict__.get("client")
                    client_cn = getattr(client, "configured_network", None) if client is not None else None
                    if client_cn is not None and client_cn.network_id == active_id:
                        client.configured_network = None
            except Exception:
                pass
        self._update_configure_buttons()
        self._refresh_idle_cn_presence()

    def _on_client_configured_network_enrolled(self, source, network):
        if self.client is not source:
            return
        silent = bool(getattr(source, "_last_cn_enroll_silent", False))
        logger.info("Configured network saved on Client (name=%r, silent=%s).", network.name, silent)
        self._cn_configure_in_progress = False
        self._cn_active_network_id = network.network_id
        try:
            self._get_cn_store().clear_manual_disconnect(network.network_id)
        except Exception:
            pass
        self._update_configure_buttons()
        if not silent:
            self._auto_enable_configured_startup()
            self._set_status(
                f'Status: Configured network "{network.name}" saved (key {network.short_fingerprint()}). '
                'Auto-connect enabled on any Wi-Fi or LAN.',
                "green",
                error_code=OK,
            )

    def _on_client_configured_network_rejected(self, source, reason):
        if self.client is not source:
            return
        logger.warning("Configure Network rejected on Client (%s).", reason)
        self._cn_configure_in_progress = False
        self._update_configure_buttons()
        self._set_status(
            f"Status: Configured network setup failed ({reason}).",
            "red",
            error_code=CONFIGURED_NETWORK_FAILED,
        )

    def _stop_idle_cn_presence(self):
        engine = self.__dict__.get("_cn_presence_engine")
        self._cn_presence_engine = None
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass

    def _start_idle_cn_presence(self, *, send_initial_burst=True, reason="idle", suppress_network_id=None):
        if (
            self.__dict__.get("_close_started", False)
            or self.__dict__.get("server") is not None
            or self.__dict__.get("client") is not None
        ):
            return False
        try:
            store = self._get_cn_store()
            enabled = [net for net in store.load_networks() if net.auto_connect]
        except Exception:
            return False
        if not enabled:
            return False
        self._stop_idle_cn_presence()
        engine_cls = _resolve("ConfiguredNetworkPresenceEngine")
        engine = engine_cls(
            store=store,
            local_machine_id=windows_machine_id(),
            on_peer_verified=lambda net, peer, peer_ip, peer_ready=False: self.after(
                0,
                lambda: self._on_idle_cn_peer_verified(net, peer, peer_ip, peer_ready=peer_ready),
            ),
        )
        if suppress_network_id:
            engine.suppress_network(
                suppress_network_id,
                _resolve("COOLDOWN_AFTER_MANUAL_STOP_SECONDS"),
            )
        self._cn_presence_engine = engine
        return engine.start(send_initial_burst=send_initial_burst, reason=reason)

    def _refresh_idle_cn_presence(self):
        if (
            self.__dict__.get("_close_started", False)
            or self.__dict__.get("server") is not None
            or self.__dict__.get("client") is not None
        ):
            return False
        self._stop_idle_cn_presence()
        return self._start_idle_cn_presence(send_initial_burst=False, reason="networks_changed")

    def _on_idle_cn_peer_verified(self, network, _peer_member, peer_ip, *, peer_ready=False):
        del peer_ready
        if (
            self.__dict__.get("_close_started", False)
            or self.__dict__.get("server") is not None
            or self.__dict__.get("client") is not None
        ):
            return
        local_role = network.local_role(windows_machine_id())
        if local_role == "server":
            self._start_configured_network_server(network)
        elif local_role == "client":
            self._start_configured_network_client(network, peer_ip=peer_ip)

    def _init_configured_networks(self):
        self._cn_init_timer = None
        if (
            self.__dict__.get("_close_started", False)
            or self.__dict__.get("server") is not None
            or self.__dict__.get("client") is not None
        ):
            return
        try:
            store = self._get_cn_store()
            trigger = store.consume_autostart_trigger()
        except Exception:
            return
        if trigger is not None:
            network = store.find_network(trigger["network_id"])
            if network is not None and network.auto_connect:
                if trigger["role"] == "server":
                    self._start_configured_network_server(network, auto_background=True)
                    return
                if trigger["role"] == "client":
                    self._start_configured_network_client(
                        network,
                        peer_ip=trigger.get("peer_ip"),
                        auto_background=True,
                    )
                    return
        self._start_idle_cn_presence(send_initial_burst=True, reason="gui_startup")

    def _activate_configured_network(self, network):
        self._stop_idle_cn_presence()
        local_role = network.local_role(windows_machine_id())
        if local_role == "server":
            self._start_configured_network_server(network)
        elif local_role == "client":
            self._start_configured_network_client(network, peer_ip=None)

    def _start_configured_network_server(self, network, *, auto_background=False):
        self._stop_idle_cn_presence()
        self._start_cursor_spinner()
        try:
            self._get_cn_store().clear_manual_disconnect(network.network_id)
        except Exception:
            pass
        self._cn_auto_connecting = bool(auto_background)
        if auto_background:
            set_daemon = self.__dict__.get("set_daemon_mode")
            if set_daemon is None and "tk" in self.__dict__:
                set_daemon = self.set_daemon_mode
            if set_daemon is not None:
                set_daemon(True)
        tabview = self.__dict__.get("tabview")
        if tabview is not None:
            restore_saved_role(tabview, "server")
        port_entry = self.__dict__.get("server_port_entry")
        if port_entry is not None:
            port_entry.delete(0, "end")
            port_entry.insert(0, str(network.port))
        self._configured_server_port = network.port
        self._cn_active_network_id = network.network_id
        self._cn_pending_topology = (
            _resolve("deserialize_topology_for_network")(network.topology)
            if network.topology is not None
            else None
        )
        self._firewall_start_warning = None
        onboarding = self.__dict__.get("firewall_onboarding")
        if onboarding is not None:
            try:
                onboarding.refresh(network.port)
                if hasattr(self, "_render_firewall_inspection"):
                    self._render_firewall_inspection(onboarding.inspection)
                if onboarding.inspection.state is FirewallState.DEVELOPMENT:
                    self._firewall_start_warning = "Development firewall rule targets Python."
                elif onboarding.inspection.state is FirewallState.PUBLIC_ONLY:
                    self._firewall_start_warning = (
                        "Public Wi-Fi detected: use a Configured Network or strong password on shared networks."
                    )
                elif onboarding.inspection.state is not FirewallState.READY:
                    self._firewall_start_warning = (
                        "Firewall setup was skipped; remote connections may be blocked."
                    )
            except Exception:
                self._firewall_start_warning = None
        self._start_server_after_firewall(
            network.port,
            None,
            allow_password_auth=False,
            configured_network_id=network.network_id,
        )

    def _cancel_cn_auto_connect(self):
        self._cancel_after_timer("_cn_auto_connect_timer")
        self._cn_auto_connect_target = None

    def _start_configured_network_client(self, network, *, peer_ip=None, auto_background=False):
        self._stop_idle_cn_presence()
        self._cancel_client_auto_reconnect()
        self._cancel_cn_auto_connect()
        self._start_cursor_spinner()
        try:
            self._get_cn_store().clear_manual_disconnect(network.network_id)
        except Exception:
            pass
        self._cn_auto_connecting = bool(auto_background)
        if auto_background:
            set_daemon = self.__dict__.get("set_daemon_mode")
            if set_daemon is None and "tk" in self.__dict__:
                set_daemon = self.set_daemon_mode
            if set_daemon is not None:
                set_daemon(True)
        tabview = self.__dict__.get("tabview")
        if tabview is not None:
            restore_saved_role(tabview, "client")
        server_member = network.server_member()
        ip_entry = self.__dict__.get("client_ip_entry")
        if ip_entry is not None:
            ip_entry.set(server_member.windows_name or network.name)
        port_entry = self.__dict__.get("client_port_entry")
        if port_entry is not None:
            port_entry.delete(0, "end")
            port_entry.insert(0, str(network.port))
        self._cn_active_network_id = network.network_id
        self._cn_auto_connect_target = {
            "network": network,
            "peer_ip": peer_ip,
            "attempt": 0,
            "deadline": time.monotonic() + 20.0,
        }
        self._set_status(
            f'Status: Connecting to configured network "{network.name}"...',
            "orange",
            error_code=OK,
        )
        self._attempt_cn_auto_connect()

    def _attempt_cn_auto_connect(self):
        self._cn_auto_connect_timer = None
        target = self.__dict__.get("_cn_auto_connect_target")
        if target is None or self.__dict__.get("_close_started", False):
            return
        network = target["network"]
        attempt = target["attempt"]
        target["attempt"] = attempt + 1
        peer_ip = target.get("peer_ip")
        server_member = network.server_member()
        saved_record = (
            {
                "role": "server",
                "mac": server_member.mac,
                "name": server_member.windows_name,
                "port": network.port,
                "machine_id": server_member.machine_id,
            }
            if (server_member.mac or server_member.machine_id)
            else None
        )
        direct_ip = peer_ip if (peer_ip and attempt < 4) else None
        self._start_client_connection(
            target_text=server_member.windows_name or network.name,
            port=network.port,
            password="",
            saved_record=saved_record,
            direct_ip=direct_ip,
            configured_network=network,
            auto_reconnect=True,
        )

    def _init_overlay(self):
        from app.input_geometry import windows_work_area, work_area_geometry

        self.overlay = ctk.CTkToplevel(self)
        self.overlay.title("Conduit")
        apply_window_icon(self.overlay)
        left, top, right, bottom = windows_work_area()
        self.overlay.geometry(work_area_geometry((left, top, right, bottom)))
        self.overlay.overrideredirect(True)
        self.overlay_center_x = (right - left) // 2
        self.overlay_center_y = (bottom - top) // 2
        self.overlay.attributes("-alpha", 0.01) # Almost invisible
        self.overlay.config(cursor="none") # Hide host cursor
        self.overlay.attributes("-topmost", True)
        
        # Bind events
        for motion_seq in ("<Motion>", "<B1-Motion>", "<B2-Motion>", "<B3-Motion>", "<B4-Motion>", "<B5-Motion>"):
            self.overlay.bind(motion_seq, self.on_overlay_motion)
        self.overlay.bind("<ButtonPress>", self.on_overlay_press)
        self.overlay.bind("<ButtonRelease>", self.on_overlay_release)
        self.overlay.bind("<MouseWheel>", self.on_overlay_scroll)
        self.overlay.bind("<FocusOut>", self.on_overlay_focus_out)
        
        self.overlay.withdraw() # Hide it initially
        self.last_x = self.overlay_center_x
        self.last_y = self.overlay_center_y
        self.warp_count = 0

    def _close_remote_view(self, *, recreate_overlay=False):
        view = self.__dict__.get('remote_view')
        if view is not None:
            self.remote_view = None
            view.close()
            self._remote_overlay_handoff = None
            self._remote_overlay_ready = False
            self.overlay_active = False
            overlay = self.__dict__.get('overlay')
            if overlay is not None:
                try:
                    overlay.grab_release()
                except Exception:
                    pass
                try:
                    overlay.withdraw()
                except Exception:
                    pass
                try:
                    overlay.destroy()
                except Exception:
                    pass
                self.overlay = None
            if recreate_overlay:
                self._init_overlay()

    def _is_server_running(self):
        server = self.__dict__.get('server')
        if server is None:
            return False
        if hasattr(server, '_running'):
            return bool(server._running)
        control = getattr(server, 'control_network', None)
        return bool(getattr(control, 'running', False))

    def _server_primary_rect(self):
        server = self.__dict__.get('server')
        topology = getattr(server, 'active_topology', None) if server is not None else None
        if topology is None:
            topology = self.topology_editor.state.draft
        group = next(
            p.group for p in topology.machines
            if p.group.machine_id == topology.server_id
        )
        return next(d.rect for d in group.displays if d.primary and d.enabled)

    def _on_remote_mode_toggled(self):
        if not self._is_server_running():
            return
        remote_choice = self.__dict__.get('remote_mode_var')
        remote_enabled = remote_choice is not None and bool(remote_choice.get())
        if remote_enabled:
            if self.__dict__.get('remote_view') is not None:
                return
            overlay = self.__dict__.get('overlay')
            if overlay is None or (hasattr(overlay, 'winfo_exists') and not overlay.winfo_exists()):
                self._init_overlay()
            try:
                primary = self._server_primary_rect()
                from app.remote_view import RemoteView
                view = RemoteView(self, self.server, primary)
                self.remote_view = view
                self.server.set_remote_viewport(view.viewport)
            except Exception as error:
                logger.error('Could not start remote viewer (%s)', error_name(error))
                if remote_choice is not None:
                    remote_choice.set(False)
                if self.__dict__.get('remote_view') is not None:
                    self._close_remote_view(recreate_overlay=True)
                else:
                    overlay = self.__dict__.get('overlay')
                    if overlay is not None:
                        self._remote_overlay_handoff = None
                        self._remote_overlay_ready = False
                        self.overlay_active = False
                        try:
                            overlay.destroy()
                        except Exception:
                            pass
                        self.overlay = None
                        self._init_overlay()
                self.server.set_remote_viewport(None)
                self._set_status(
                    'Status: Remote viewer could not start. Staying in standard mode.',
                    'orange',
                    error_code=REMOTE_VIEW_START_FAILED,
                )
        else:
            self.server.set_remote_viewport(None)
            self._close_remote_view(recreate_overlay=True)

    def _sync_remote_primary(self, topology):
        view = self.__dict__.get('remote_view')
        if view is None:
            return
        group = next(p.group for p in topology.machines if p.group.machine_id == topology.server_id)
        primary = next(d.rect for d in group.displays if d.primary and d.enabled)
        self.server.remote_viewport = (primary.right - primary.left, primary.bottom - primary.top)
        router = getattr(self.server, 'input_router', None)
        if router is not None:
            router.remote_viewport = self.server.remote_viewport
        view.set_primary(primary)

    def _remote_canvas_origin(self, canvas):
        root_x = canvas.winfo_rootx()
        root_y = canvas.winfo_rooty()
        view = self.__dict__.get("remote_view")
        primary = getattr(view, "primary", None) if view is not None else None
        if primary is not None and root_x == 0 and root_y == 0:
            return int(primary.left), int(primary.top)
        return int(root_x), int(root_y)

    def _warp_remote_entry_cursor(self, canvas, entry_x, entry_y):
        if not isinstance(canvas, tkinter.Misc) or sys.platform != "win32":
            return None, None
        try:
            root_x, root_y = self._remote_canvas_origin(canvas)
        except Exception:
            return None, None
        target_screen = (int(root_x + entry_x), int(root_y + entry_y))
        observed_screen = None
        input_handler = getattr(getattr(self, "server", None), "input_handler", None)
        injector = getattr(input_handler, "inject_position", None)
        if callable(injector):
            try:
                observed_screen = injector(*target_screen)
            except Exception:
                observed_screen = None
        if observed_screen is None:
            try:
                import ctypes
                from ctypes import wintypes

                ctypes.windll.user32.SetCursorPos(*target_screen)
                point = wintypes.POINT()
                if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                    observed_screen = (int(point.x), int(point.y))
            except Exception:
                observed_screen = None
        return target_screen, observed_screen

    def show_overlay(self):
        from app.input_router import RemoteClient, Transitioning
        requested_router = getattr(self.server, 'input_router', None)
        requested_handoff = getattr(getattr(requested_router, 'state', None), 'handoff_id', None)

        def _show():
            try:
                router = getattr(self.server, 'input_router', None)
                # Capture notifications are queued on Tk. Ownership may have
                # returned locally before this callback gets to run.
                if router is None or router is not requested_router:
                    return
                state = router.state
                if getattr(state, 'handoff_id', None) != requested_handoff:
                    return
                if isinstance(state, Transitioning) and state.acknowledged:
                    # begin_remote_capture posts this callback before the
                    # acknowledgement commits RemoteClient. Don't lose it.
                    self.after(10, _show)
                    return
                if not isinstance(state, RemoteClient):
                    return
                if (self.__dict__.get('remote_view') is not None
                        and self.__dict__.get('overlay_active', False)
                        and '_remote_overlay_handoff' in self.__dict__
                        and self.__dict__.get('_remote_overlay_handoff') == state.handoff_id):
                    return
                if self.overlay and self.overlay.winfo_exists():
                    # Ignore mapping/focusing motion events until entry warp finishes.
                    self._remote_overlay_handoff = None
                    self._remote_overlay_ready = False
                    self.overlay_active = True
                    self.overlay.deiconify() # Show it
                    self.overlay.focus_force()
                    self.overlay.grab_set()
                    self.transfer_toast.raise_if_visible()

                    # Initial position
                    if self.__dict__.get('remote_view') is not None:
                        self.overlay.config(cursor=getattr(self.remote_view, '_pointer_style', None) or 'arrow')
                        canvas = self.remote_view.canvas
                        primary = getattr(self.remote_view, 'primary', None)
                        if primary is not None:
                            try:
                                from app.input_geometry import set_physical_toplevel_rect
                                set_physical_toplevel_rect(
                                    self.overlay,
                                    (primary.left, primary.top, primary.right, primary.bottom),
                                )
                            except Exception:
                                pass
                        canvas.update_idletasks()
                        view = self.__dict__.get('remote_view')
                        if view is not None and getattr(view, 'receiver', None) is not None:
                            view.receiver.resize(*view.viewport)
                        entry_x = self.overlay_center_x
                        entry_y = self.overlay_center_y
                        target_rect, proj, pos = self._get_remote_geometry_and_projection()
                        expected_side = None
                        if target_rect is not None and proj is not None and pos is not None:
                            from app.input_geometry import (
                                expected_entry_side,
                                project_safe_viewport_entry,
                                viewport_point_matches_entry_side,
                            )
                            entry_x, entry_y = project_safe_viewport_entry(target_rect, proj, pos)
                            expected_side = expected_entry_side(target_rect, pos)

                        self.last_x = entry_x
                        self.last_y = entry_y
                        self._remote_overlay_handoff = state.handoff_id
                        self._warp_remote_entry_cursor(canvas, entry_x, entry_y)
                        canvas.event_generate('<Motion>', warp=True, x=entry_x, y=entry_y, when='tail')

                        entry_token = object()
                        self._remote_overlay_entry = entry_token
                        entry_event = f'<<ConduitRemoteEntryReady-{id(entry_token)}>>'
                        entry_completed = False

                        def _entry_ready(event):
                            nonlocal entry_completed
                            if entry_completed:
                                return
                            entry_completed = True
                            try:
                                canvas.unbind(entry_event, binding_id)
                            except Exception:
                                pass
                            current = getattr(router, 'state', None)
                            if (self.overlay_active and getattr(self.server, 'input_router', None) is router
                                    and isinstance(current, RemoteClient)
                                    and current.handoff_id == state.handoff_id
                                    and self.__dict__.get('_remote_overlay_entry') is entry_token
                                    and self.__dict__.get('_remote_overlay_handoff') == state.handoff_id):
                                obs_vp = None
                                if isinstance(canvas, tkinter.Misc) and sys.platform == "win32":
                                    try:
                                        import ctypes
                                        from ctypes import wintypes

                                        point = wintypes.POINT()
                                        if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                                            rx, ry = self._remote_canvas_origin(canvas)
                                            obs_vp = (int(point.x) - rx, int(point.y) - ry)
                                            if (proj is not None and expected_side is not None
                                                    and not viewport_point_matches_entry_side(proj, obs_vp, expected_side)):
                                                self._warp_remote_entry_cursor(canvas, entry_x, entry_y)
                                    except Exception:
                                        pass
                                self.last_x = entry_x
                                self.last_y = entry_y
                                self._remote_overlay_ready = True

                        binding_id = canvas.bind(entry_event, _entry_ready)
                        canvas.event_generate(entry_event, when='tail')
                        if isinstance(canvas, tkinter.Misc) and not canvas.winfo_ismapped():
                            self.after(20, lambda: _entry_ready(None))
                    else:
                        self.last_x = self.overlay_center_x
                        self.last_y = self.overlay_center_y
                        self.warp_count = 2
                        self.overlay.event_generate('<Motion>', warp=True, x=self.overlay_center_x, y=self.overlay_center_y)
            except Exception as error:
                logger.debug("Could not show overlay: %s", error_name(error))
        self.after(0, _show)

    def _get_remote_geometry_and_projection(self):
        router = getattr(self.server, 'input_router', None)
        state = getattr(router, 'state', None)
        if router is None or not hasattr(router, 'topology') or router.topology is None or state is None:
            return None, None, None

        pos = getattr(state, 'position', None)
        machine_id = getattr(state, 'machine_id', None)
        display_id = getattr(state, 'display_id', None)
        if pos is None:
            pos = getattr(state, 'destination_position', None)
            machine_id = getattr(state, 'destination_machine_id', None)
            display_id = getattr(state, 'destination_display_id', None)

        target_rect = None
        if machine_id and display_id:
            for m in router.topology.machines:
                if m.group.machine_id == machine_id:
                    for d in m.group.displays:
                        if d.display_id == display_id:
                            target_rect = d.rect
                            break
                    if target_rect is not None:
                        break

        if target_rect is None:
            return None, None, None

        from app.input_geometry import fit_projection

        view = self.__dict__.get('remote_view')
        if view is not None and getattr(view, 'viewport', None):
            w = max(1, int(view.viewport[0]))
            h = max(1, int(view.viewport[1]))
        else:
            viewport = view.canvas if view is not None else self.overlay
            w = max(1, viewport.winfo_width())
            h = max(1, viewport.winfo_height())
        proj = fit_projection((w, h), target_rect)

        return target_rect, proj, pos

    def hide_overlay(self):
        self._remote_overlay_handoff = None
        self._remote_overlay_ready = False
        def _hide():
            try:
                if self.overlay and self.overlay.winfo_exists():
                    self.overlay_active = False
                    try:
                        self.overlay.grab_release()
                    except Exception:
                        pass
                    self.overlay.withdraw()
            except Exception as error:
                logger.debug("Could not hide overlay: %s", error_name(error))
        self.after(0, _hide)

    def on_overlay_motion(self, event):
        if self.__dict__.get('remote_view') is not None:
            from app.input_router import RemoteClient
            state = getattr(getattr(self.server, 'input_router', None), 'state', None)
            if (not self.overlay_active or not self.__dict__.get('_remote_overlay_ready', False)
                    or not isinstance(state, RemoteClient)
                    or self.__dict__.get('_remote_overlay_handoff') != state.handoff_id):
                return

            canvas = self.remote_view.canvas
            if hasattr(event, 'x_root') and hasattr(event, 'y_root'):
                root_x, root_y = self._remote_canvas_origin(canvas)
                x = event.x_root - root_x
                y = event.y_root - root_y
            else:
                x, y = event.x, event.y
            dx, dy = x - self.last_x, y - self.last_y
            self.last_x, self.last_y = x, y
            if dx == 0 and dy == 0:
                return

            target_rect, proj, _ = self._get_remote_geometry_and_projection()
            if target_rect is not None and proj is not None:
                from app.input_geometry import project_viewport_to_client
                client_x, client_y = project_viewport_to_client(target_rect, proj, x, y)
                if self.server:
                    self.server.on_mouse_position(client_x, client_y)
            elif dx != 0 or dy != 0:
                if self.server:
                    self.server.on_mouse_move(dx, dy)
            return

        # Original relative motion trap for non-remote-view offscreen mode:
        if self.warp_count > 0:
            self.warp_count -= 1
            self.last_x = event.x
            self.last_y = event.y
            return

        dx = event.x - self.last_x
        dy = event.y - self.last_y
        
        # Flawless warp artifact filter: 
        # A jump of > 50 pixels is impossible for normal mouse movement in a few ms.
        # This perfectly filters out the -100px jump caused by the warp below!
        if abs(dx) > 50 or abs(dy) > 50:
            self.last_x = event.x
            self.last_y = event.y
            return
            
        if dx != 0 or dy != 0:
            if self.server:
                self.server.on_mouse_move(dx, dy)
                
            # If we get too close to the edges of the overlay, re-center the mouse 
            if abs(event.x - self.overlay_center_x) > 100 or abs(event.y - self.overlay_center_y) > 100:
                self.warp_count = 1
                self.overlay.event_generate('<Motion>', warp=True, x=self.overlay_center_x, y=self.overlay_center_y)
                
            self.last_x = event.x
            self.last_y = event.y

    def on_overlay_press(self, event):
        if not self.server: return
        if getattr(getattr(self.server, "input_handler", None), "mouse_button_listener", None):
            return
        button_map = {1: 'left', 2: 'middle', 3: 'right'}
        btn = button_map.get(event.num)
        if btn:
            self.server.on_mouse_click(btn, True)

    def on_overlay_release(self, event):
        if not self.server: return
        if getattr(getattr(self.server, "input_handler", None), "mouse_button_listener", None):
            return
        button_map = {1: 'left', 2: 'middle', 3: 'right'}
        btn = button_map.get(event.num)
        if btn:
            self.server.on_mouse_click(btn, False)

    def on_overlay_scroll(self, event):
        if not self.server: return
        if getattr(getattr(self.server, "input_handler", None), "mouse_button_listener", None):
            return
        # Windows Tkinter reports scroll in event.delta (usually multiples of 120)
        dy = 1 if event.delta > 0 else -1
        self.server.on_mouse_scroll(0, dy)

    def on_overlay_focus_out(self, event):
        # If the user opens the Snipping Tool (Win+Shift+S) or Alt-Tabs natively,
        # the overlay loses focus. We MUST return the cursor to the Server automatically.
        if self.overlay_active and self.server and self.server.control_connected:
            if self.__dict__.get('remote_view') is not None:
                # Keyboard remains captured and forwarded while the GUI is hidden.
                return
            is_opening = getattr(self.server, 'is_local_browser_handoff_opening', None)
            if callable(is_opening) and is_opening():
                logger.info("Overlay lost focus during incoming local browser handoff; reclaiming capture focus.")
                try:
                    self.overlay.lift()
                    self.overlay.focus_force()
                    self.overlay.grab_set()
                except Exception:
                    pass
                return
            logger.info("Overlay lost focus (e.g. Snipping Tool). Switching back to Server.")
            # This is a local recovery, not an authenticated topology edge
            # from a Client. The edge path rejects a missing session/topology
            # and otherwise leaves the overlay capturing subsequent drags.
            self.server._return_cursor_to_server()

def run_mainloop(app):
    try:
        app.mainloop()
    finally:
        try:
            exists = app.winfo_exists()
        except AttributeError:
            exists = True
        except (RuntimeError, tkinter.TclError, Exception):
            exists = False
        if exists:
            app.on_close()


def run_gui():
    import ctypes
    # Give source launches their own taskbar group instead of Python's icon.
    set_process_app_user_model_id()
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE ensures winfo_screenheight matches pynput physical pixels
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
        
    ctk.set_appearance_mode("dark")
    app = ConduitGUI()
    run_mainloop(app)
