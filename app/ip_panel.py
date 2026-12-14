"""Live machine names, IPv4 addresses, and MAC addresses. No saved history here."""
import socket
import customtkinter as ctk

from app.machine_network import mac_for_ipv4


def live_addresses(app, local_ip):
    # A standalone Tk preview inherits a window-manager method named client.
    server = vars(app).get('server')
    client = vars(app).get('client')
    if server is not None:
        sessions = server.session_registry.ready_sessions()
        rows = []
        for session in sessions:
            sock = session.control_lane.sock
            if sock is None:
                continue
            try:
                server_ip = sock.getsockname()[0]
            except OSError:
                continue
            if not rows:
                rows.append(('Server · This PC', server_ip))
            if session.peer_address:
                rows.append((f'Client {session.slot}', session.peer_address))
        return rows or [('Server · This PC', local_ip())]
    if client is not None and client._all_lanes_live():
        control = client.control_network
        sock = control.sock
        if sock is not None:
            try:
                remote = sock.getpeername()[0]
                local = sock.getsockname()[0]
            except OSError:
                pass  # Closed between the readiness check and the address lookup.
            else:
                slot = (control.session_info or {}).get('slot')
                label = f'Client {slot}' if slot else 'Client'
                return [('Server', remote), (f'{label} · This PC', local)]
    return [('This PC · IPv4', local_ip())]


def live_machine_info(app, local_ip, *, local_name=None, mac_lookup=None):
    """Return live role, Windows name, IPv4, and MAC for Server, Clients, or This PC."""
    if local_name is None:
        local_name = socket.gethostname()
    if mac_lookup is None:
        mac_lookup = mac_for_ipv4

    server = vars(app).get('server')
    client = vars(app).get('client')
    if server is not None:
        sessions = server.session_registry.ready_sessions()
        rows = []
        for session in sessions:
            sock = session.control_lane.sock
            if sock is None:
                continue
            try:
                server_ip = sock.getsockname()[0]
            except OSError:
                continue
            if not rows:
                rows.append({
                    'role_label': 'Server · This PC',
                    'name': local_name,
                    'ip': server_ip,
                    'mac': mac_lookup(server_ip),
                })
            if session.peer_address:
                rows.append({
                    'role_label': f'Client {session.slot}',
                    'name': getattr(session, 'windows_name', None),
                    'ip': session.peer_address,
                    'mac': getattr(session, 'peer_mac', None) or mac_lookup(session.peer_address),
                })
        if rows:
            return rows
        ip = local_ip()
        return [{
            'role_label': 'Server · This PC',
            'name': local_name,
            'ip': ip,
            'mac': mac_lookup(ip),
        }]

    if client is not None and client._all_lanes_live():
        control = client.control_network
        sock = control.sock
        if sock is not None:
            try:
                remote = sock.getpeername()[0]
                local = sock.getsockname()[0]
            except OSError:
                pass
            else:
                info = control.session_info or {}
                slot = info.get('slot')
                label = f'Client {slot}' if slot else 'Client'
                return [
                    {
                        'role_label': 'Server',
                        'name': info.get('server_windows_name'),
                        'ip': remote,
                        'mac': info.get('server_mac_address') or mac_lookup(remote),
                    },
                    {
                        'role_label': f'{label} · This PC',
                        'name': getattr(client, 'windows_name', None) or local_name,
                        'ip': local,
                        'mac': mac_lookup(local),
                    },
                ]

    ip = local_ip()
    return [{
        'role_label': 'This PC',
        'name': local_name,
        'ip': ip,
        'mac': mac_lookup(ip),
    }]


class IPPanel(ctk.CTkFrame):
    def __init__(self, parent, app):
        super().__init__(parent, fg_color='transparent')
        self.app = app
        self.timer = None
        self.previous = None
        self._mac_cache = {}
        ctk.CTkLabel(self, text='Machine info', font=('Segoe UI', 20, 'bold')).pack(
            anchor='w', padx=14, pady=12)
        self.rows = ctk.CTkScrollableFrame(self, fg_color='transparent')
        self.rows.pack(fill='both', expand=True, padx=14)

    def start(self):
        self.stop()
        self._poll()

    def stop(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None

    def destroy(self):
        self.stop()
        super().destroy()

    def _cached_mac_lookup(self, ip):
        if not ip:
            return None
        cached = self._mac_cache.get(ip)
        if cached is not None:
            return cached
        resolved = mac_for_ipv4(ip)
        if resolved is not None:
            self._mac_cache[ip] = resolved
        return resolved

    def _poll(self):
        from app.gui import get_local_ip

        items = live_machine_info(self.app, get_local_ip, mac_lookup=self._cached_mac_lookup)
        snapshot = tuple(
            (item['role_label'], item.get('name'), item.get('ip'), item.get('mac'))
            for item in items
        )
        if snapshot != self.previous:
            self.previous = snapshot
            for child in self.rows.winfo_children():
                child.destroy()
            multiple = len(items) > 1
            for item in items:
                role = item['role_label']
                name = item.get('name')
                heading = f'{role} — {name}' if name else role
                self._heading(heading)
                ip = item.get('ip') or ''
                mac = item.get('mac')
                if ip == '0.0.0.0' or (ip.startswith('127.') and not multiple):
                    self._empty('No network address available')
                else:
                    self._value_row('IP', ip, 'Copy IP')
                if mac:
                    self._value_row('MAC', mac, 'Copy MAC')
                else:
                    self._empty('MAC: Unavailable')
        self.timer = self.after(1500, self._poll)

    def _heading(self, title):
        ctk.CTkLabel(self.rows, text=title, font=('Segoe UI', 15, 'bold')).pack(anchor='w', pady=(10, 2))

    def _empty(self, text):
        ctk.CTkLabel(self.rows, text=text, text_color='#bdbdbd').pack(anchor='w')

    def _value_row(self, kind, value, copy_label):
        row = ctk.CTkFrame(self.rows, fg_color='transparent')
        row.pack(fill='x', pady=2)
        ctk.CTkLabel(row, text=f'{kind}: {value}').pack(side='left')
        button = ctk.CTkButton(row, text=copy_label, width=84, fg_color='#404040')
        button.pack(side='right', padx=5, pady=5)

        def copy():
            self.clipboard_clear()
            self.clipboard_append(value)
            button.configure(text='Copied')
            button.after(1400, lambda: button.configure(text=copy_label))

        button.configure(command=copy)


MachineInfoPanel = IPPanel
