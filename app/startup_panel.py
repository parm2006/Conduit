"""Shared startup editor for the installed application."""
import customtkinter as ctk
from app.keyboard_navigation import install_keyboard_navigation

from app.startup import installed_startup
from app.window_icon import apply_window_icon, set_process_app_user_model_id


_MODE_CONFIGURED_LABEL = 'Configured networks only'
_MODE_ALWAYS_LABEL = 'Always'


class StartupPanel(ctk.CTkFrame):
    def __init__(self, parent, *, finish=None):
        super().__init__(parent, fg_color='transparent')
        self.finish = finish
        ctk.CTkLabel(self, text='Startup', font=('Segoe UI', 20, 'bold')).pack(anchor='w', padx=16, pady=10)
        row = ctk.CTkFrame(self, fg_color='transparent')
        row.pack(fill='x', padx=10)
        self.enabled = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(row, text='Open on startup', variable=self.enabled, command=self.refresh,
                        width=120).pack(side='left')
        self.choice = ctk.CTkOptionMenu(
            row,
            values=[_MODE_CONFIGURED_LABEL, _MODE_ALWAYS_LABEL],
            width=192,
            dynamic_resizing=False,
            command=self.refresh,
        )
        self.choice.set(_MODE_CONFIGURED_LABEL)
        self.choice.pack(side='right')
        self.note = ctk.CTkLabel(self, text='', wraplength=290, justify='left')
        self.note.pack(padx=12, pady=12, anchor='w')
        self.save = ctk.CTkButton(self, text='Continue' if finish else 'Save', command=self.submit)
        self.save.pack(side='bottom', pady=10)
        self.status = ctk.CTkLabel(self, text='', wraplength=280)
        self.status.pack(side='bottom')
        self.refresh()

    def destroy(self):
        # CTk's native menu leaves its scaling callback registered after teardown.
        menu = self.choice._dropdown_menu
        ctk.ScalingTracker.remove_widget(menu._set_scaling, menu)
        super().destroy()

    @staticmethod
    def _configured_network_count():
        try:
            from app.configured_networks import ConfiguredNetworkStore

            return sum(1 for net in ConfiguredNetworkStore().load_networks() if net.auto_connect)
        except Exception:
            return None

    def reload(self):
        saved = installed_startup('read')
        if isinstance(saved, str) and saved in ('manual', 'configured', 'enable'):
            mode = saved
            available = True
        else:
            mode = 'manual'
            available = False
        self.enabled.set(mode != 'manual')
        self.choice.set(_MODE_ALWAYS_LABEL if mode == 'enable' else _MODE_CONFIGURED_LABEL)
        self.save.configure(state='normal' if available else 'disabled')
        self.refresh()
        if not available:
            self.status.configure(text='Windows startup task unavailable.')

    def refresh(self, *_):
        enabled = self.enabled.get()
        self.choice.configure(state='normal' if enabled else 'disabled')
        self.status.configure(text='Windows startup task unavailable.' if self.save.cget('state') == 'disabled' else '')
        if not enabled:
            self.note.configure(
                text='Open Conduit manually with its desktop or Start menu shortcut.'
            )
            return
        if self.choice.get() == _MODE_ALWAYS_LABEL:
            self.note.configure(text='Open Conduit at Windows sign-in on any network.')
            return
        count = self._configured_network_count()
        if count is None:
            self.note.configure(
                text=(
                    'Listen silently for your verified configured-network peers on any Wi-Fi or LAN '
                    'and auto-open Conduit when a peer comes online.'
                )
            )
        elif count == 0:
            self.note.configure(
                text=(
                    '0 auto-connect networks saved yet. Connect to a PC once and click Configure Network '
                    'to enable automatic connections on any Wi-Fi or LAN.'
                )
            )
        else:
            noun = 'network' if count == 1 else 'networks'
            self.note.configure(
                text=(
                    f'Listen silently for {count} auto-connect {noun} on any Wi-Fi or LAN. '
                    'Conduit auto-opens and connects when a verified peer comes online.'
                )
            )

    def submit(self):
        mode = 'manual'
        if self.enabled.get():
            mode = 'enable' if self.choice.get() == _MODE_ALWAYS_LABEL else 'configured'
        if self.finish:
            self.finish(mode)
            return
        result = installed_startup(mode)
        if result == 5:
            self.status.configure(text='Open Conduit as administrator to save startup changes.')
        elif result == 0:
            self.status.configure(text='Saved')
        else:
            self.status.configure(text='Could not save. Check Windows Task Scheduler and try again.')


def setup_dialog():
    set_process_app_user_model_id()
    ctk.set_appearance_mode('dark')
    root = ctk.CTk()
    install_keyboard_navigation(root)
    apply_window_icon(root, is_root=True)
    root.after(250, lambda: apply_window_icon(root, is_root=True))
    root.title('Conduit Setup · Startup')
    root.geometry('460x360')
    result = 'manual'

    def finish(mode):
        nonlocal result
        result = mode
        root.destroy()

    StartupPanel(root, finish=finish).pack(fill='both', expand=True, padx=12, pady=12)
    root.lift()
    root.mainloop()
    return result
