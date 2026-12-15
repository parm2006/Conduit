"""Live connection addresses. No history or saved connection targets."""
import customtkinter as ctk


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


class IPPanel(ctk.CTkFrame):
    def __init__(self, parent, app):
        super().__init__(parent, fg_color='transparent')
        self.app = app
        self.timer = None
        self.previous = None
        ctk.CTkLabel(self, text='IP addresses', font=('Segoe UI', 20, 'bold')).pack(
            anchor='w', padx=14, pady=12)
        self.rows = ctk.CTkFrame(self, fg_color='transparent')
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

    def _poll(self):
        from app.gui import get_local_ip

        rows = live_addresses(self.app, get_local_ip)
        if rows != self.previous:
            self.previous = rows
            for child in self.rows.winfo_children():
                child.destroy()
            for label, ip in rows:
                self._heading(label)
                if ip == '0.0.0.0' or (ip.startswith('127.') and len(rows) == 1):
                    self._empty('No network address available')
                else:
                    self._address(ip)
        self.timer = self.after(1500, self._poll)

    def _heading(self, title):
        ctk.CTkLabel(self.rows, text=title, font=('Segoe UI', 15, 'bold')).pack(anchor='w', pady=(10, 2))

    def _empty(self, text):
        ctk.CTkLabel(self.rows, text=text, text_color='#bdbdbd').pack(anchor='w')

    def _address(self, ip):
        row = ctk.CTkFrame(self.rows, fg_color='transparent')
        row.pack(fill='x', pady=2)
        ctk.CTkLabel(row, text=ip).pack(side='left')
        button = ctk.CTkButton(row, text='Copy IP', width=76, fg_color='#404040')
        button.pack(side='right', padx=5, pady=5)

        def copy():
            self.clipboard_clear()
            self.clipboard_append(ip)
            button.configure(text='Copied')
            button.after(1400, lambda: button.configure(text='Copy IP'))

        button.configure(command=copy)
