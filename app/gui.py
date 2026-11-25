import customtkinter as ctk
import logging
import queue
import socket
import sys
import threading
import time
from pathlib import Path
from tkinter import messagebox

from app.debug_log_exchange import (
    win32_cursor_info,
    win32_cursor_pos,
    win32_dpi_context,
    win32_window_rect,
)
from app.server import ConduitServer
from app.client import ConduitClient
from app.file_transfer.toast import TransferToast
from app.crypto import certificate_fingerprint, pairing_code_from_fingerprint
from app.keyboard_nav import (
    disable_textbox_tab_trap,
    focus_first_available,
    focus_target,
    install_tab_traversal,
    make_button_keyboard_accessible,
    make_combobox_keyboard_accessible,
    make_entry_keyboard_accessible,
    make_switch_keyboard_accessible,
    make_tabview_keyboard_accessible,
    tabview_tab_buttons,
)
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
    FIREWALL_ACTION_CANCELLED,
    FIREWALL_ACTION_FAILED,
    FIREWALL_START_CANCELLED,
    FIREWALL_START_FAILED,
    OK,
    PAIRING_IDENTITY_CLEAR_FAILED,
    REMOTE_VIEW_START_FAILED,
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
from app.session import CandidateDecision, PENDING_CLIENT_COLOR

logger = logging.getLogger(__name__)

def configure_main_window(window):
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
        "Allow Conduit Server on private local networks?\n\n"
        f"Windows will allow this Conduit executable to receive TCP "
        f"connections on ports {spec.tcp_ports} and UDP video streaming on "
        f"port {spec.udp_ports} from devices on your local network. Public "
        "networks remain blocked."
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
        "Scope: Private networks and LocalSubnet only. Public networks remain "
        "blocked."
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

    buttons = []
    if repair_required:
        btn = ctk.CTkButton(
            dialog,
            text="Repair and start",
            command=lambda: choose("repair"),
        )
        btn.pack(fill="x", padx=40, pady=4)
        buttons.append(btn)
    elif configure_allowed:
        btn = ctk.CTkButton(
            dialog,
            text="Configure and start",
            command=lambda: choose("configure"),
        )
        btn.pack(fill="x", padx=40, pady=4)
        buttons.append(btn)
    if not repair_required:
        btn = ctk.CTkButton(
            dialog,
            text="Start without setup",
            command=lambda: choose("without_setup"),
        )
        btn.pack(fill="x", padx=40, pady=4)
        buttons.append(btn)
    cancel_btn = ctk.CTkButton(
        dialog,
        text="Cancel",
        fg_color="gray",
        command=lambda: choose("cancel"),
    )
    cancel_btn.pack(fill="x", padx=40, pady=4)
    buttons.append(cancel_btn)
    for btn in buttons:
        make_button_keyboard_accessible(btn)
    install_tab_traversal(dialog, lambda: buttons)
    dialog.bind("<Escape>", lambda _e: choose("cancel"))
    dialog.protocol("WM_DELETE_WINDOW", lambda: choose("cancel"))
    dialog.grab_set()
    dialog.after_idle(lambda: focus_first_available(buttons))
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
        
        icon_path = Path(__file__).parent / "assets" / "app_icon.ico"
        if icon_path.exists():
            try:
                self.iconbitmap(str(icon_path))
            except Exception:
                pass
        configure_main_window(self)
        
        self.server = None
        self.client = None
        self.preferences = UserPreferences()
        self.firewall_onboarding = FirewallOnboarding(
            scheduler=lambda callback: self.after(0, callback),
        )
        self._firewall_refresh_token = None
        self._firewall_start_warning = None
        saved_role = self.preferences.load_role()
        self.legacy_layout_position = self.preferences.load_client_position()
        self.known_hosts = self.load_known_hosts()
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
        make_tabview_keyboard_accessible(self.tabview)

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
        make_entry_keyboard_accessible(self.server_port_entry)
        self.server_port_entry.bind(
            "<KeyRelease>",
            lambda event: self._schedule_firewall_refresh(),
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
        make_button_keyboard_accessible(self.firewall_action_btn)
        
        self.server_password_label = ctk.CTkLabel(self.tab_server, text="Password:")
        self.server_password_label.pack(pady=2)
        self.server_password_entry = ctk.CTkEntry(
            self.tab_server,
            show="*",
            textvariable=self.shared_password,
        )
        self.server_password_entry.pack(pady=2)
        enable_textbox_qol(self.server_password_entry)
        make_entry_keyboard_accessible(self.server_password_entry)
        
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
        
        self.server_start_btn = ctk.CTkButton(self.tab_server, text="Start Server", command=self.start_server)
        make_button_keyboard_accessible(self.server_start_btn)
        self.server_start_btn.pack(pady=10)
        self.server_stop_btn = ctk.CTkButton(self.tab_server, text="Stop Server", fg_color="red", hover_color="darkred", command=self.stop_server)
        make_button_keyboard_accessible(self.server_stop_btn)
        self.remote_mode_var = tkinter.BooleanVar(value=False)
        self.remote_mode_toggle = ctk.CTkSwitch(
            self.tab_server, text='Remote Mode', variable=self.remote_mode_var,
        )
        make_switch_keyboard_accessible(self.remote_mode_toggle)
        self.remote_mode_toggle.pack(side='bottom', pady=12)
        
        # Client UI
        self.client_ip_label = ctk.CTkLabel(self.tab_client, text="Server IP:")
        self.client_ip_label.pack(pady=5)
        
        default_ip = self.known_hosts[0]['ip'] if self.known_hosts else "127.0.0.1"
        ip_list = [h['ip'] for h in self.known_hosts] if self.known_hosts else ["127.0.0.1"]
        
        self.client_ip_entry = ctk.CTkComboBox(self.tab_client, values=ip_list, command=self.on_ip_select)
        self.client_ip_entry.set(default_ip)
        self.client_ip_entry.pack(pady=5)
        enable_textbox_qol(self.client_ip_entry)
        make_combobox_keyboard_accessible(self.client_ip_entry)
        
        self.client_port_label = ctk.CTkLabel(self.tab_client, text="Port:")
        self.client_port_label.pack(pady=5)
        self.client_port_entry = ctk.CTkEntry(self.tab_client)
        default_port = (
            str(self.known_hosts[0]['port'])
            if self.known_hosts
            else str(DEFAULT_BASE_PORT)
        )
        self.client_port_entry.insert(0, default_port)
        self.client_port_entry.pack(pady=5)
        enable_textbox_qol(self.client_port_entry)
        make_entry_keyboard_accessible(self.client_port_entry)
        
        self.client_password_label = ctk.CTkLabel(self.tab_client, text="Password:")
        self.client_password_label.pack(pady=5)
        self.client_password_entry = ctk.CTkEntry(
            self.tab_client,
            show="*",
            textvariable=self.shared_password,
        )
        self.client_password_entry.pack(pady=5)
        enable_textbox_qol(self.client_password_entry)
        make_entry_keyboard_accessible(self.client_password_entry)
        
        self.client_connect_btn = ctk.CTkButton(self.tab_client, text="Connect", command=self.connect_client)
        make_button_keyboard_accessible(self.client_connect_btn)
        self.client_connect_btn.pack(pady=10)
        self.client_disconnect_btn = ctk.CTkButton(self.tab_client, text="Disconnect", fg_color="red", hover_color="darkred", command=self.disconnect_client)
        make_button_keyboard_accessible(self.client_disconnect_btn)

        self.repair_btn = ctk.CTkButton(
            self.tab_client, text="Forget saved identity and re-pair",
            command=self.clear_client_trust,
        )
        make_button_keyboard_accessible(self.repair_btn)
        self.repair_btn.pack(pady=5)

        self.status_text = ctk.CTkTextbox(self, height=92, wrap="word")
        self.status_text.grid(row=1, column=0, padx=20, pady=(0, 14), sticky="nsew")
        disable_textbox_tab_trap(self.status_text)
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
            self, self.tabview, on_close=self.on_close,
            on_available=lambda version: self._set_status(
                f"Conduit {version} is available. Open Updates to download it.", "cyan", error_code=OK,
            ),
        )
        self.update_panel = self.update_navigation.panel
        install_tab_traversal(self, self._keyboard_focus_order)
        self.after_idle(self._focus_initial_control)

    def _keyboard_focus_order(self):
        nav = self.__dict__.get("update_navigation")
        if nav is not None and nav.page.winfo_ismapped():
            panel = self.__dict__.get("update_panel")
            controls = [nav.back]
            if panel is not None:
                controls.append(panel.action)
            return controls
        tabview = self.__dict__.get("tabview")
        tabs = tabview_tab_buttons(tabview) if tabview is not None else []
        role = tabview.get() if tabview is not None else "Server (Host)"
        if role == "Server (Host)":
            editor = self.__dict__.get("topology_editor")
            controls = [
                *tabs,
                self.server_port_entry,
                self.firewall_action_btn,
                self.server_password_entry,
            ]
            if editor is not None:
                controls.extend([editor.cancel_button, editor.apply_button])
            controls.extend([
                self.server_start_btn,
                self.server_stop_btn,
                self.remote_mode_toggle,
            ])
        else:
            controls = [
                *tabs,
                self.client_ip_entry,
                self.client_port_entry,
                self.client_password_entry,
                self.client_connect_btn,
                self.client_disconnect_btn,
                self.repair_btn,
            ]
        if nav is not None:
            controls.append(nav.button)
        return controls

    def _focus_initial_control(self):
        try:
            if self.focus_get() is None:
                focus_first_available(self._keyboard_focus_order())
        except Exception:
            pass

    def _ensure_control_focus(self, preferred, fallback=None):
        if "tk" not in self.__dict__:
            return
        try:
            current = self.focus_get()
        except Exception:
            return
        fallback_target = focus_target(fallback) if fallback is not None else None
        if current in (None, self, fallback, fallback_target):
            target = focus_target(preferred)
            if target is not None and target.winfo_exists():
                target.focus_set()

    def load_known_hosts(self):
        try:
            return self.preferences.load_successful_hosts()
        except Exception as error:
            logger.error("Failed to load known hosts (%s)", error_name(error))
        return []

    def save_known_host(self, ip, port):
        try:
            self.preferences.save_successful_host(ip, port)
            self.known_hosts = self.preferences.load_successful_hosts()
            self.client_ip_entry.configure(values=[h['ip'] for h in self.known_hosts])
            self.client_ip_entry.set(self.known_hosts[0]['ip'])
            self.client_port_entry.delete(0, 'end')
            self.client_port_entry.insert(0, str(self.known_hosts[0]['port']))
        except Exception as error:
            logger.error("Failed to save known host (%s)", error_name(error))

    def on_ip_select(self, choice):
        for host in self.known_hosts:
            if host['ip'] == choice:
                self.client_port_entry.delete(0, 'end')
                self.client_port_entry.insert(0, str(host['port']))
                break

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
        }:
            self._firewall_start_warning = (
                "Development firewall rule targets Python."
                if onboarding.inspection.state is FirewallState.DEVELOPMENT
                else None
            )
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

    def _start_server_after_firewall(self, port, password):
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
            
        self.server = ConduitServer(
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
            group = next(p.group for p in self.topology_editor.state.draft.machines
                         if p.group.machine_id == self.topology_editor.state.draft.server_id)
            primary = next(d.rect for d in group.displays if d.primary and d.enabled)
            self.server.remote_viewport = (primary.right - primary.left, primary.bottom - primary.top)
        
        if self.server.start():
            toggle = self.__dict__.get('remote_mode_toggle')
            if toggle is not None:
                toggle.configure(state='disabled')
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
            fingerprint = certificate_fingerprint(self.server.identity.cert_path)
            code = pairing_code_from_fingerprint(fingerprint)
            recovery = (
                "\nA damaged identity was replaced; existing clients must re-pair."
                if self.server.identity.recovered else ""
            )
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
            self.server_stop_btn.pack(pady=10)
            self._ensure_control_focus(self.server_stop_btn, fallback=self.server_start_btn)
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
            self._set_status(
                "Status: Could not start server\n"
                "Close any other Conduit server (including the installed app), "
                "or choose a different port.",
                "red",
                error_code=SERVER_START_FAILED,
            )

    def connect_client(self):
        ip = self.client_ip_entry.get()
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
        
        if self.client:
            self.client.disconnect()
            
        client = ConduitClient(
            password=password,
            on_transfer_status=self._on_transfer_status,
            fingerprint_approval=self._approve_fingerprint,
            on_app_shutdown=self._on_emergency_exit_global,
        )
        self.client = client
        client.on_reload_callback = lambda: self.after(0, self.reconnect_client)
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
            lambda data, source=client: self._hide_topology_toast(source),
        )
        client.control_network.register_callback(
            'topology_cancelled',
            lambda data, source=client: self._hide_topology_toast(source),
        )
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        client.set_screen_size(screen_width, screen_height)
        
        self._set_status(
            f"Status: Connecting to {ip}:{port}...",
            "orange",
            error_code=OK,
        )
        self.client_connect_btn.configure(state="disabled")
        
        def _on_connect_result(success, error_msg):
            # This is called from a background thread, use after() to update GUI safely
            self.after(
                0,
                lambda: self._handle_connect_result(
                    client, success, error_msg, ip, port
                ),
            )
            
        client.connect(ip, port, _on_connect_result)

    def _handle_connect_result(self, source, success, error_msg, ip, port):
        if self.client is not source:
            return
        self.client_connect_btn.configure(state="normal")
        self._is_reloading = False
        if success:
            save_role_safely(self.preferences, "client")
            self._set_status(
                f"Status: Connected to {ip}:{port}",
                "green",
                error_code=OK,
            )
            self.save_known_host(ip, port)
            self.client_connect_btn.pack_forget()
            self.client_disconnect_btn.pack(pady=10)
            self._ensure_control_focus(self.client_disconnect_btn, fallback=self.client_connect_btn)
        else:
            toast = self.__dict__.get("topology_toast")
            if toast is not None:
                toast.hide()
            self._set_status(
                f"Status: Connection failed\n{error_msg}",
                "red",
                error_code=CLIENT_CONNECTION_FAILED,
                client_name=getattr(source, "windows_name", None),
                client_specific=True,
            )
            self._ensure_control_focus(self.client_connect_btn)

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

    def _intentional_disconnect_ids(self):
        session_ids = self.__dict__.get(
            "_intentional_disconnect_session_ids"
        )
        if session_ids is None:
            session_ids = set()
            self._intentional_disconnect_session_ids = session_ids
        return session_ids

    def stop_server(self):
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
                    exchange = getattr(server, 'exchange_debug_logs_before_close', None)
                    if callable(exchange):
                        try:
                            exchange(reason='server_stopping')
                        except Exception:
                            pass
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
        self.server_start_btn.pack(pady=10)
        self._ensure_control_focus(self.server_start_btn, fallback=self.server_stop_btn)
        editor = self.__dict__.get("topology_editor")
        if editor is not None:
            self._set_topology_action_mode("apply")
        self._set_status("Status: Server stopped", "gray", error_code=OK)
        self.ensure_visible()

    def disconnect_client(self, target_client=None):
        if target_client is not None and self.client is not target_client:
            return
        if target_client is None:
            self._is_reloading = False
        self._hide_connection_toasts()
        client = self.client if target_client is None else target_client
        if self.client is client:
            self.client = None
        if client:
            if getattr(client, 'control_connected', False) and getattr(client, 'control_network', None):
                if target_client is None:
                    exchange = getattr(client, 'exchange_debug_logs_before_close', None)
                    if callable(exchange):
                        try:
                            exchange(reason='client_disconnecting')
                        except Exception:
                            pass
                try:
                    client.control_network.send_message({'type': 'disconnect_notice', 'reason': 'client_disconnecting'})
                    time.sleep(0.05)
                except Exception:
                    pass
            client.disconnect()
        if self.client is None:
            self.client_disconnect_btn.pack_forget()
            self.client_connect_btn.pack(pady=10)
            self.client_connect_btn.configure(state="normal")
            self._ensure_control_focus(self.client_connect_btn, fallback=self.client_disconnect_btn)
            self._set_status("Status: Disconnected", "gray", error_code=OK)
            self.ensure_visible()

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

    def _on_server_client_connected(self, data):
        self.after(
            0,
            lambda: self._set_status(
                "Status: Client Connected!", "green", error_code=OK
            ),
        )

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
            if self._record_topology_rescan_inventory(
                source,
                session_id,
                group,
            ):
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
            if (
                not display_changed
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
                data.get("color", PENDING_CLIENT_COLOR),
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
        previous = self.__dict__.get("_replacement_dialog")
        if previous is not None:
            try:
                previous.destroy()
            except Exception:
                pass
        dialog = ctk.CTkToplevel(self)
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

        buttons = []
        for session in source.session_registry.active_sessions():
            btn = ctk.CTkButton(
                dialog,
                text=f"Replace {session.label}",
                command=lambda session_id=session.session_id: choose(
                    CandidateDecision.REPLACE,
                    session_id,
                ),
            )
            btn.pack(fill="x", padx=34, pady=4)
            buttons.append(btn)
        reject_btn = ctk.CTkButton(
            dialog,
            text="Reject",
            fg_color="#374151",
            command=lambda: choose(CandidateDecision.REJECT),
        )
        reject_btn.pack(fill="x", padx=34, pady=4)
        buttons.append(reject_btn)
        for btn in buttons:
            make_button_keyboard_accessible(btn)
        install_tab_traversal(dialog, lambda: buttons)
        dialog.bind("<Escape>", lambda _e: choose(CandidateDecision.REJECT))
        dialog.after_idle(lambda: focus_first_available(buttons))
        dialog.protocol(
            "WM_DELETE_WINDOW",
            lambda: choose(CandidateDecision.REJECT),
        )
        dialog.after(
            15000,
            lambda: choose(CandidateDecision.REJECT),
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
        if CandidateDecision(decision) is CandidateDecision.REPLACE:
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
        if not result.is_valid:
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
            self.preferences.save_active_topology(candidate)
            self._set_status(
                "Status: Machine layout reset", "green", error_code=OK
            )
            return True
        except Exception as error:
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
        if not success:
            self._reveal_reload_layout_failure()
            self._set_status(
                "Status: Client did not accept the layout. The previous layout is still active.",
                "red",
                error_code=CLIENT_TOPOLOGY_REJECTED,
                client_specific=True,
            )
            return
        self.topology_editor.state.commit(candidate)
        self._sync_remote_primary(candidate)
        self._reload_auto_applying = False
        self._set_topology_action_mode("reset")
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
        if self.server is not None and self.server.control_connected:
            self._notify_ready_clients(
                self.server,
                {'type': 'topology_applied'},
            )
        self._set_status(
            "Status: Machine layout reset", "green", error_code=OK
        )
        if not reload_auto_applying:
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
        editor = self.__dict__.get("topology_editor")
        if editor is not None:
            machine_id = data.get("peer_identity")
            if machine_id and not windows_name:
                windows_name = next(
                    (
                        placed.group.windows_name
                        for placed in editor.state.draft.machines
                        if placed.group.machine_id == machine_id
                    ),
                    None,
                )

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
                if windows_name and not intentional_disconnect:
                    self._show_client_disconnect_warning(windows_name)

            self.after(0, remove_disconnected_client)
        if source:
            def show_reset_required_if_active():
                if self.server is source:
                    self._set_status(
                        "Status: Client disconnected. Mouse routing is paused; reconnect the layout and press Reset.",
                        "orange",
                        error_code=CLIENT_TOPOLOGY_DISCONNECTED,
                        client_name=windows_name,
                        client_specific=True,
                    )

            self.after(0, show_reset_required_if_active)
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

    def set_daemon_mode(self, hidden):
        """Set window visibility to background daemon mode (hidden) or visible mode."""
        def _apply():
            try:
                if hidden and self.state() != "withdrawn":
                    self.withdraw()
                    logger.info("[DAEMON] Conduit GUI hidden in background daemon mode.")
                elif not hidden and self.state() == "withdrawn":
                    self.deiconify()
                    self.lift()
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
                if isinstance(self.server, ConduitServer):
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
                if self.state() == "withdrawn":
                    self.deiconify()
                    self.lift()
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
                    if isinstance(endpoint, ConduitServer):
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
            host = self.client_ip_entry.get()
            port = int(self.client_port_entry.get())
            store = self.client.trust_store if self.client else None
            if store is None:
                from app.trust import PeerTrustStore
                store = PeerTrustStore()
            cleared = store.clear(store.peer_id(host, port))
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

    def on_close(self):
        if self.__dict__.get("_close_started", False):
            return
        self._close_started = True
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
        if self.server:
            exchange = getattr(self.server, 'exchange_debug_logs_before_close', None)
            if callable(exchange):
                try:
                    exchange(reason='window_closing')
                except Exception:
                    pass
            self.server.stop()
        if self.client:
            client, self.client = self.client, None
            exchange = getattr(client, 'exchange_debug_logs_before_close', None)
            if callable(exchange):
                try:
                    exchange(reason='window_closing')
                except Exception:
                    pass
            client.disconnect()
        self.destroy()

    def _init_overlay(self):
        from app.input_geometry import windows_work_area, work_area_geometry

        self.overlay = ctk.CTkToplevel(self)
        self.overlay.title("Conduit")
        icon_path = Path(__file__).parent / "assets" / "app_icon.ico"
        if icon_path.is_file():
            overlay = self.overlay

            def apply_overlay_icon():
                if overlay.winfo_exists():
                    overlay.iconbitmap(str(icon_path))

            apply_overlay_icon()
            # CTkToplevel schedules its own Windows icon at 200 ms.
            overlay.after(250, apply_overlay_icon)
        left, top, right, bottom = windows_work_area()
        geom = work_area_geometry((left, top, right, bottom))
        if isinstance(self.overlay, tkinter.Toplevel):
            tkinter.Toplevel.wm_geometry(self.overlay, geom)
        else:
            self.overlay.geometry(geom)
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

    def _close_remote_view(self):
        view = self.__dict__.get('remote_view')
        if view is not None:
            self.remote_view = None
            view.close()
            self.hide_overlay()
            # Recreate the ordinary capture overlay with its original geometry.
            self.overlay.destroy()
            self.overlay = None

    def _sync_remote_primary(self, topology):
        machines_summary = []
        for p in getattr(topology, "machines", ()) or ():
            grp = getattr(p, "group", None)
            displays = []
            for d in getattr(grp, "displays", ()) or ():
                r = getattr(d, "rect", None)
                displays.append({
                    "id": getattr(d, "display_id", None),
                    "rect": (r.left, r.top, r.right, r.bottom) if r is not None else None,
                    "dpi": getattr(d, "dpi_percent", None),
                    "primary": getattr(d, "primary", None),
                    "enabled": getattr(d, "enabled", None),
                })
            machines_summary.append({
                "machine_id": getattr(grp, "machine_id", None),
                "name": getattr(grp, "windows_name", None),
                "pos": (getattr(p, "x", None), getattr(p, "y", None)),
                "displays": displays,
            })
        view = self.__dict__.get('remote_view')
        if view is None:
            logger.info(
                "[diag][topology] server=%s version=%s remote_view=None machines=%s",
                getattr(topology, "server_id", None),
                getattr(topology, "version", None),
                machines_summary,
            )
            return
        group = next(p.group for p in topology.machines if p.group.machine_id == topology.server_id)
        primary = next(d.rect for d in group.displays if d.primary and d.enabled)
        self.server.remote_viewport = (primary.right - primary.left, primary.bottom - primary.top)
        router = getattr(self.server, 'input_router', None)
        if router is not None:
            router.remote_viewport = self.server.remote_viewport
        logger.info(
            "[diag][topology] server=%s version=%s remote_viewport=%s primary=%s machines=%s",
            topology.server_id,
            getattr(topology, "version", None),
            self.server.remote_viewport,
            (primary.left, primary.top, primary.right, primary.bottom),
            machines_summary,
        )
        view.set_primary(primary)

    def _warp_remote_entry_cursor(self, canvas, entry_x, entry_y):
        if not isinstance(canvas, tkinter.Misc) or sys.platform != "win32":
            return None, None
        try:
            root_x = canvas.winfo_rootx()
            root_y = canvas.winfo_rooty()
        except Exception:
            return None, None
        view = self.__dict__.get("remote_view")
        primary = getattr(view, "primary", None) if view is not None else None
        if primary is not None and root_x == 0 and root_y == 0:
            root_x, root_y = primary.left, primary.top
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
                    return  # A queued duplicate must not restart the entry warp.
                if self.overlay and self.overlay.winfo_exists():
                    # Mapping/focusing can itself deliver mouse events. Do not
                    # treat them as input for the newly acknowledged handoff.
                    pre_warp_cursor = win32_cursor_pos()
                    self._diag_entry_queued_at = time.monotonic()
                    self._diag_pre_ready_dropped = 0
                    self._diag_pre_ready_first = None
                    self._diag_pre_ready_last = None
                    self._diag_motion_seq = 0
                    self._diag_near_edge_logged = 0
                    self._remote_overlay_handoff = None
                    self._remote_overlay_ready = False
                    self._remote_overlay_first_motion = False
                    self.overlay_active = True
                    self.overlay.deiconify() # Show it
                    self.overlay.focus_force()
                    self.overlay.grab_set()
                    self.transfer_toast.raise_if_visible()
                    
                    # Initial position
                    if self.__dict__.get('remote_view') is not None:
                        self.overlay.config(cursor=self.remote_view.viewer_cursor)
                        canvas = self.remote_view.canvas
                        primary = getattr(self.remote_view, 'primary', None)
                        if (isinstance(self.overlay, tkinter.Misc)
                                and sys.platform == "win32"
                                and primary is not None):
                            try:
                                import win32con
                                import win32gui
                                from app.input_geometry import work_area_geometry
                                tkinter.Toplevel.wm_geometry(
                                    self.overlay,
                                    work_area_geometry((primary.left, primary.top, primary.right, primary.bottom)),
                                )
                                hwnd = win32gui.GetAncestor(self.overlay.winfo_id(), win32con.GA_ROOT)
                                win32gui.SetWindowPos(
                                    hwnd,
                                    win32con.HWND_TOPMOST,
                                    primary.left,
                                    primary.top,
                                    primary.right - primary.left,
                                    primary.bottom - primary.top,
                                    win32con.SWP_NOACTIVATE,
                                )
                                self.overlay.update_idletasks()
                            except Exception:
                                pass
                        canvas.update_idletasks()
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
                        self._remote_overlay_expected_side = expected_side
                        self._remote_overlay_projection = proj
                        target_screen, observed_screen = self._warp_remote_entry_cursor(
                            canvas, entry_x, entry_y
                        )
                        try:
                            ov_winfo = (
                                self.overlay.winfo_rootx(),
                                self.overlay.winfo_rooty(),
                                self.overlay.winfo_width(),
                                self.overlay.winfo_height(),
                            )
                        except Exception:
                            ov_winfo = None
                        try:
                            cv_winfo = (
                                canvas.winfo_rootx(),
                                canvas.winfo_rooty(),
                                canvas.winfo_width(),
                                canvas.winfo_height(),
                            )
                        except Exception:
                            cv_winfo = None
                        try:
                            ov_hwnd = self.overlay.winfo_id()
                        except Exception:
                            ov_hwnd = 0
                        target_rect_tuple = (
                            (target_rect.left, target_rect.top, target_rect.right, target_rect.bottom)
                            if target_rect is not None else None
                        )
                        primary_tuple = (
                            (primary.left, primary.top, primary.right, primary.bottom)
                            if primary is not None else None
                        )
                        logger.info(
                            '[diag][entry] show_overlay handoff=%s display=%s pre_warp=%s primary=%s '
                            'ov_winfo=%s ov_winrect=%s cv_winfo=%s target_rect=%s proj=%s '
                            'client_pos=%s expected_side=%s entry=(%s,%s) target_screen=%s '
                            'observed_screen=%s viewer_cursor=%s win_cursor_info=%s',
                            state.handoff_id,
                            state.display_id,
                            pre_warp_cursor,
                            primary_tuple,
                            ov_winfo,
                            win32_window_rect(ov_hwnd),
                            cv_winfo,
                            target_rect_tuple,
                            proj,
                            pos,
                            expected_side,
                            entry_x,
                            entry_y,
                            target_screen,
                            observed_screen,
                            getattr(self.remote_view, 'viewer_cursor', None),
                            win32_cursor_info(),
                        )
                        if (observed_screen is not None and proj is not None
                                and expected_side is not None and target_screen is not None):
                            root_x = target_screen[0] - entry_x
                            root_y = target_screen[1] - entry_y
                            observed_viewport = (
                                observed_screen[0] - root_x,
                                observed_screen[1] - root_y,
                            )
                            if not viewport_point_matches_entry_side(proj, observed_viewport, expected_side):
                                logger.warning(
                                    '[remote-entry] Wrong-side placement handoff=%s expected_side=%s target_viewport=(%s,%s) observed_viewport=%s projection=%s',
                                    state.handoff_id,
                                    expected_side,
                                    entry_x,
                                    entry_y,
                                    observed_viewport,
                                    proj,
                                )
                        logger.info(
                            '[remote-entry] Queued handoff=%s display=%s side=%s source=%s viewport_entry=(%s,%s) target_screen=%s observed_screen=%s projection=%s',
                            state.handoff_id,
                            state.display_id,
                            expected_side,
                            pos,
                            entry_x,
                            entry_y,
                            target_screen,
                            observed_screen,
                            proj,
                        )
                        # Queue the entry behind pending mapping motions. An
                        # event count is unreliable across DPI/window managers.
                        canvas.event_generate('<Motion>', warp=True, x=entry_x, y=entry_y, when='tail')

                        entry_token = object()
                        self._remote_overlay_entry = entry_token
                        entry_event = f'<<ConduitRemoteEntryReady-{id(entry_token)}>>'

                        def _entry_ready(event):
                            canvas.unbind(entry_event, binding_id)
                            current = getattr(router, 'state', None)
                            if (self.overlay_active and self.server.input_router is router
                                    and isinstance(current, RemoteClient)
                                    and current.handoff_id == state.handoff_id
                                    and self.__dict__.get('_remote_overlay_entry') is entry_token
                                    and self.__dict__.get('_remote_overlay_handoff') == state.handoff_id):
                                obs_vp = None
                                post_rewarp = None
                                if isinstance(canvas, tkinter.Misc) and sys.platform == "win32":
                                    try:
                                        import ctypes
                                        from ctypes import wintypes
                                        point = wintypes.POINT()
                                        if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                                            rx = canvas.winfo_rootx()
                                            ry = canvas.winfo_rooty()
                                            if primary is not None and rx == 0 and ry == 0:
                                                rx, ry = primary.left, primary.top
                                            obs_vp = (int(point.x) - rx, int(point.y) - ry)
                                            if (proj is not None and expected_side is not None
                                                    and not viewport_point_matches_entry_side(proj, obs_vp, expected_side)):
                                                logger.warning(
                                                    '[remote-entry] Re-warping stale cursor before ready handoff=%s expected_side=%s observed_viewport=%s target_viewport=(%s,%s)',
                                                    state.handoff_id,
                                                    expected_side,
                                                    obs_vp,
                                                    entry_x,
                                                    entry_y,
                                                )
                                                _, post_rewarp = self._warp_remote_entry_cursor(canvas, entry_x, entry_y)
                                    except Exception:
                                        pass
                                elapsed_ms = (
                                    time.monotonic()
                                    - self.__dict__.get('_diag_entry_queued_at', time.monotonic())
                                ) * 1000.0
                                try:
                                    ready_cv = (
                                        canvas.winfo_rootx(),
                                        canvas.winfo_rooty(),
                                        canvas.winfo_width(),
                                        canvas.winfo_height(),
                                    )
                                except Exception:
                                    ready_cv = None
                                logger.info(
                                    '[diag][entry] ready handoff=%s elapsed_ms=%.1f dropped=%d '
                                    'first_drop=%s last_drop=%s live_cursor=%s canvas_winfo=%s '
                                    'obs_vp=%s entry=(%s,%s) post_rewarp=%s',
                                    state.handoff_id,
                                    elapsed_ms,
                                    self.__dict__.get('_diag_pre_ready_dropped', 0),
                                    self.__dict__.get('_diag_pre_ready_first'),
                                    self.__dict__.get('_diag_pre_ready_last'),
                                    win32_cursor_pos(),
                                    ready_cv,
                                    obs_vp,
                                    entry_x,
                                    entry_y,
                                    post_rewarp,
                                )
                                self.last_x = entry_x
                                self.last_y = entry_y
                                self._remote_overlay_first_motion = True
                                self._remote_overlay_ready = True
                                logger.info('[remote-entry] Ready handoff=%s display=%s', state.handoff_id, state.display_id)

                        # A non-motion marker flushes Tk's coalesced motions
                        # ahead of it. after_idle alone can run BEFORE those
                        # motions on Windows, and the warp may be coalesced.
                        binding_id = canvas.bind(entry_event, _entry_ready)
                        canvas.event_generate(entry_event, when='tail')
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

        view = self.__dict__.get('remote_view')
        viewport = view.canvas if view is not None else self.overlay
        raw_w = viewport.winfo_width()
        raw_h = viewport.winfo_height()
        if (raw_w <= 1 or raw_h <= 1) and view is not None and getattr(view, 'viewport', None):
            w, h = max(1, view.viewport[0]), max(1, view.viewport[1])
        else:
            w, h = max(1, raw_w), max(1, raw_h)
        client_w = max(1, target_rect.right - target_rect.left)
        client_h = max(1, target_rect.bottom - target_rect.top)
        scale = min(w / client_w, h / client_h)
        fitted_w = max(1, round(client_w * scale))
        fitted_h = max(1, round(client_h * scale))
        dest_x = (w - fitted_w) // 2
        dest_y = (h - fitted_h) // 2
        proj = (dest_x, dest_y, fitted_w, fitted_h)

        return target_rect, proj, pos

    def hide_overlay(self):
        # Invalidate input immediately, before the queued Tk hide runs.
        try:
            caller = sys._getframe(1).f_code.co_name
        except Exception:
            caller = "unknown"
        prev_handoff = self.__dict__.get('_remote_overlay_handoff')
        was_active = self.__dict__.get('overlay_active', False)
        was_ready = self.__dict__.get('_remote_overlay_ready', False)
        if was_active or prev_handoff is not None:
            logger.info(
                '[diag][overlay] hide_overlay caller=%s prev_handoff=%s was_active=%s was_ready=%s motion_seq=%s',
                caller,
                prev_handoff,
                was_active,
                was_ready,
                self.__dict__.get('_diag_motion_seq', 0),
            )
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
                dropped = self.__dict__.get('_diag_pre_ready_dropped', 0) + 1
                self._diag_pre_ready_dropped = dropped
                drop_sample = (
                    getattr(event, 'x_root', None),
                    getattr(event, 'y_root', None),
                    getattr(event, 'x', None),
                    getattr(event, 'y', None),
                )
                if self.__dict__.get('_diag_pre_ready_first') is None:
                    self._diag_pre_ready_first = drop_sample
                self._diag_pre_ready_last = drop_sample
                if dropped <= 5:
                    logger.info(
                        '[diag][motion-dropped] handoff=%s count=%d active=%s ready=%s ov_handoff=%s sample=%s',
                        getattr(state, 'handoff_id', None),
                        dropped,
                        self.__dict__.get('overlay_active', False),
                        self.__dict__.get('_remote_overlay_ready', False),
                        self.__dict__.get('_remote_overlay_handoff'),
                        drop_sample,
                    )
                return

            # Canvas events bubble to the Toplevel binding with coordinates
            # relative to their original widget. The renderer fits to Canvas.
            canvas = self.remote_view.canvas
            try:
                canvas_root = (canvas.winfo_rootx(), canvas.winfo_rooty())
            except Exception:
                canvas_root = (0, 0)
            try:
                canvas_wh = (canvas.winfo_width(), canvas.winfo_height())
            except Exception:
                canvas_wh = None
            has_root = hasattr(event, 'x_root') and hasattr(event, 'y_root')
            if has_root:
                x = event.x_root - canvas_root[0]
                y = event.y_root - canvas_root[1]
            else:
                x, y = event.x, event.y
            dx, dy = x - self.last_x, y - self.last_y
            self.last_x, self.last_y = x, y
            if dx == 0 and dy == 0:
                return

            if self.__dict__.pop('_remote_overlay_first_motion', False):
                expected_side = self.__dict__.get('_remote_overlay_expected_side')
                saved_proj = self.__dict__.get('_remote_overlay_projection')
                if expected_side is not None and saved_proj is not None:
                    from app.input_geometry import viewport_point_matches_entry_side
                    if not viewport_point_matches_entry_side(saved_proj, (x, y), expected_side):
                        logger.warning(
                            '[remote-entry] First motion on wrong side handoff=%s expected_side=%s viewport=(%s,%s) projection=%s',
                            state.handoff_id,
                            expected_side,
                            x,
                            y,
                            saved_proj,
                        )

            seq = self.__dict__.get('_diag_motion_seq', 0) + 1
            self._diag_motion_seq = seq
            target_rect, proj, _ = self._get_remote_geometry_and_projection()
            if target_rect is not None and proj is not None:
                dest_x, dest_y, fitted_w, fitted_h = proj
                client_w = max(1, target_rect.right - target_rect.left)
                client_h = max(1, target_rect.bottom - target_rect.top)

                norm_x = (x - dest_x) / fitted_w
                norm_y = (y - dest_y) / fitted_h
                client_x = target_rect.left + round(norm_x * client_w)
                client_y = target_rect.top + round(norm_y * client_h)
                client_x = max(target_rect.left, min(target_rect.right - 1, client_x))
                client_y = max(target_rect.top, min(target_rect.bottom - 1, client_y))

                near_edge = (
                    (x - dest_x) <= 10
                    or (dest_x + fitted_w - 1 - x) <= 10
                    or (y - dest_y) <= 10
                    or (dest_y + fitted_h - 1 - y) <= 10
                )
                near_edge_count = self.__dict__.get('_diag_near_edge_logged', 0)
                log_near_edge = near_edge and near_edge_count < 5
                if log_near_edge:
                    self._diag_near_edge_logged = near_edge_count + 1
                if seq <= 15 or abs(dx) > 60 or abs(dy) > 60 or log_near_edge or seq % 100 == 0:
                    logger.info(
                        '[diag][motion] handoff=%s seq=%d ev=(%s,%s) root=(%s,%s) '
                        'canvas_root=%s canvas_wh=%s vp=(%s,%s) delta=(%s,%s) proj=%s -> client=(%s,%s)',
                        state.handoff_id,
                        seq,
                        getattr(event, 'x', None),
                        getattr(event, 'y', None),
                        getattr(event, 'x_root', None),
                        getattr(event, 'y_root', None),
                        canvas_root,
                        canvas_wh,
                        x,
                        y,
                        dx,
                        dy,
                        proj,
                        client_x,
                        client_y,
                    )
                if self.server:
                    self.server.on_mouse_position(client_x, client_y)
            elif dx != 0 or dy != 0:
                if seq <= 15 or abs(dx) > 60 or abs(dy) > 60 or seq % 100 == 0:
                    logger.info(
                        '[diag][motion] handoff=%s seq=%d relative_fallback vp=(%s,%s) delta=(%s,%s) target_rect=%s proj=%s',
                        state.handoff_id,
                        seq,
                        x,
                        y,
                        dx,
                        dy,
                        target_rect,
                        proj,
                    )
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
            remote_view = self.__dict__.get('remote_view')
            logger.info(
                "[diag][overlay] FocusOut overlay_active=%s remote_view=%s handoff=%s ready=%s",
                self.overlay_active,
                remote_view is not None,
                self.__dict__.get('_remote_overlay_handoff'),
                self.__dict__.get('_remote_overlay_ready'),
            )
            if remote_view is not None:
                # Keyboard remains captured and forwarded while the GUI is hidden.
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
    try:
        # Give source launches their own taskbar group instead of Python's icon.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Conduit.Conduit")
    except (AttributeError, OSError):
        pass
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE ensures winfo_screenheight matches pynput physical pixels
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    logger.info("[diag][env] %s", win32_dpi_context())
        
    ctk.set_appearance_mode("dark")
    app = ConduitGUI()
    run_mainloop(app)
