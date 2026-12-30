"""Settings page for viewing and managing saved Configured Networks."""

import customtkinter as ctk


class ConfiguredNetworksPanel(ctk.CTkFrame):
    def __init__(
        self,
        parent,
        *,
        on_activate_network=None,
        on_networks_changed=None,
        store_factory=None,
        local_machine_id_fn=None,
    ):
        super().__init__(parent, fg_color='transparent')
        self.on_activate_network = on_activate_network
        self.on_networks_changed = on_networks_changed
        self._store_factory = store_factory
        self._local_machine_id_fn = local_machine_id_fn
        self._networks = []

        ctk.CTkLabel(
            self,
            text='Configured networks',
            font=('Segoe UI', 20, 'bold'),
        ).pack(anchor='w', padx=14, pady=(10, 4))
        ctk.CTkLabel(
            self,
            text=(
                'Verified groups auto-connect across any Wi-Fi or LAN using '
                'encrypted keys instead of Wi-Fi names or saved IPs.'
            ),
            wraplength=296,
            justify='left',
            text_color='#bdbdbd',
            font=('Segoe UI', 11),
        ).pack(anchor='w', padx=14, pady=(0, 8))

        self.rows = ctk.CTkScrollableFrame(self, fg_color='transparent')
        self.rows.pack(fill='both', expand=True, padx=10, pady=(0, 6))

        self.status = ctk.CTkLabel(self, text='', wraplength=290, justify='left')
        self.status.pack(side='bottom', padx=12, pady=(0, 8))

    def _store(self):
        if callable(self._store_factory):
            return self._store_factory()
        from app.configured_networks import ConfiguredNetworkStore

        return ConfiguredNetworkStore()

    def _local_id(self):
        if callable(self._local_machine_id_fn):
            return self._local_machine_id_fn()
        from app.machine_identity import windows_machine_id

        return windows_machine_id()

    def reload(self):
        self.status.configure(text='')
        for child in self.rows.winfo_children():
            child.destroy()
        try:
            self._networks = self._store().load_networks()
            local_id = self._local_id()
        except Exception:
            self._networks = []
            self.status.configure(text='Could not read saved configured networks.')
            return

        if not self._networks:
            ctk.CTkLabel(
                self.rows,
                text=(
                    'No configured networks saved yet.\n\n'
                    'Connect to another PC once using the regular Server/Client setup, '
                    'then click Configure Network.'
                ),
                wraplength=270,
                justify='left',
                text_color='#a0a0a0',
            ).pack(anchor='w', padx=8, pady=12)
            return

        for network in self._networks:
            self._render_network_card(network, local_id)

    def _render_network_card(self, network, local_id):
        card = ctk.CTkFrame(self.rows, fg_color='#2b2b2b', corner_radius=8)
        card.pack(fill='x', pady=5, padx=2)

        header = ctk.CTkFrame(card, fg_color='transparent')
        header.pack(fill='x', padx=10, pady=(8, 2))
        ctk.CTkLabel(
            header,
            text=network.name,
            font=('Segoe UI', 13, 'bold'),
            anchor='w',
        ).pack(side='left', expand=True, fill='x')

        role = network.local_role(local_id) or 'member'
        role_label = 'Server' if role == 'server' else 'Client' if role == 'client' else 'Peer'
        ctk.CTkLabel(
            header,
            text=role_label,
            font=('Segoe UI', 11),
            text_color='#78bbf2' if role == 'server' else '#42ce76',
        ).pack(side='right')

        peers = ', '.join(member.windows_name for member in network.peer_members(local_id)) or 'None'
        ctk.CTkLabel(
            card,
            text=f'Peers: {peers}\nPort {network.port}  ·  Key {network.short_fingerprint()}',
            justify='left',
            anchor='w',
            font=('Segoe UI', 11),
            text_color='#bdbdbd',
            wraplength=260,
        ).pack(anchor='w', padx=10, pady=(0, 6))

        controls = ctk.CTkFrame(card, fg_color='transparent')
        controls.pack(fill='x', padx=10, pady=(0, 8))

        auto_var = ctk.BooleanVar(value=network.auto_connect)
        ctk.CTkSwitch(
            controls,
            text='Auto',
            variable=auto_var,
            width=72,
            command=lambda nid=network.network_id, v=auto_var: self._toggle_auto(nid, v.get()),
        ).pack(side='left')

        ctk.CTkButton(
            controls,
            text='×',
            width=30,
            height=26,
            fg_color='#4a2c2c',
            hover_color='#7f1d1d',
            command=lambda nid=network.network_id: self._remove_network(nid),
        ).pack(side='right', padx=(4, 0))

        action_text = 'Start' if role == 'server' else 'Connect'
        ctk.CTkButton(
            controls,
            text=action_text,
            width=74,
            height=26,
            command=lambda net=network: self._activate(net),
        ).pack(side='right')

    def _toggle_auto(self, network_id, enabled):
        try:
            self._store().set_auto_connect(network_id, bool(enabled))
            self.status.configure(text='Auto-connect enabled.' if enabled else 'Auto-connect paused.')
            if callable(self.on_networks_changed):
                self.on_networks_changed()
        except Exception:
            self.status.configure(text='Could not update auto-connect setting.')

    def _remove_network(self, network_id):
        try:
            removed = self._store().remove_network(network_id)
            if removed:
                self.reload()
                self.status.configure(text='Configured network removed.')
                if callable(self.on_networks_changed):
                    self.on_networks_changed()
            else:
                self.status.configure(text='Network was already removed.')
        except Exception:
            self.status.configure(text='Could not remove configured network.')

    def _activate(self, network):
        if callable(self.on_activate_network):
            self.on_activate_network(network)
        else:
            self.status.configure(text='Launch from the main window to connect.')
