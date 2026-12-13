"""Shared startup editor for setup and the installed application."""
from pathlib import Path

import customtkinter as ctk
from app.keyboard_navigation import install_keyboard_navigation

from app.startup import installed_startup
from app.wifi_startup import connected_ssids, validate_names


class StartupPanel(ctk.CTkFrame):
    def __init__(self, parent, *, finish=None):
        super().__init__(parent, fg_color='transparent')
        self.finish = finish
        ctk.CTkLabel(self, text='Startup', font=('Segoe UI', 20, 'bold')).pack(anchor='w', padx=16, pady=10)
        self.names = []
        row = ctk.CTkFrame(self, fg_color='transparent')
        row.pack(fill='x', padx=10)
        self.enabled = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(row, text='Open on startup', variable=self.enabled, command=self.refresh,
                        width=120).pack(side='left')
        self.choice = ctk.CTkOptionMenu(row, values=['Always', 'Specific networks only'],
                                        width=170, dynamic_resizing=False, command=self.refresh)
        self.choice.set('Always')
        self.choice.pack(side='right')
        self.note = ctk.CTkLabel(self, text='', wraplength=282, justify='left')
        self.note.pack(padx=10, pady=6)
        self.save = ctk.CTkButton(self, text='Continue' if finish else 'Save', command=self.submit)
        self.save.pack(side='bottom', pady=10)
        self.status = ctk.CTkLabel(self, text='', wraplength=275)
        self.status.pack(side='bottom')
        self.details = ctk.CTkFrame(self, fg_color='transparent')
        add = ctk.CTkFrame(self.details, fg_color='transparent')
        add.pack(fill='x', pady=4)
        self.entry = ctk.CTkEntry(add, placeholder_text='Wi-Fi name (case sensitive)')
        self.entry.pack(side='left', expand=True, fill='x')
        self.entry.bind('<Return>', lambda event: self.add())
        ctk.CTkButton(add, text='+', width=36, command=self.add).pack(side='right', padx=4)
        self.current = ctk.CTkButton(self.details, text='+ Add current Wi-Fi', command=self.add_current)
        self.current.pack(anchor='w', pady=4)
        self.rows = ctk.CTkScrollableFrame(self.details, height=135)
        self.rows.pack(fill='both', expand=True)
        self.refresh()

    def destroy(self):
        # CTk's native menu leaves its scaling callback registered after teardown.
        menu = self.choice._dropdown_menu
        ctk.ScalingTracker.remove_widget(menu._set_scaling, menu)
        super().destroy()

    def reload(self):
        saved = installed_startup('read')
        mode, self.names = saved if isinstance(saved, tuple) else ('manual', [])
        self.entry.delete(0, 'end')
        self.enabled.set(mode != 'manual')
        self.choice.set('Specific networks only' if mode == 'wifi' else 'Always')
        self.save.configure(state='normal')
        self.refresh()
        if not isinstance(saved, tuple):
            self.save.configure(state='disabled')
            self.status.configure(text='Windows startup task unavailable.')

    def refresh(self, *_):
        enabled = self.enabled.get()
        self.choice.configure(state='normal' if enabled else 'disabled')
        self.status.configure(text='Windows startup task unavailable.' if self.save.cget('state') == 'disabled' else '')
        if enabled and self.choice.get() != 'Always':
            self.note.configure(text=f'Open at sign-in or when joining a listed Wi-Fi network. {len(self.names)}/10 saved.')
            self.details.pack(fill='both', expand=True, padx=12)
            for item in self.rows.winfo_children():
                item.destroy()
            for name in self.names:
                row = ctk.CTkFrame(self.rows)
                row.pack(fill='x', pady=2)
                ctk.CTkButton(row, text='×', width=32, command=lambda n=name: self.remove(n)).pack(side='right')
                ctk.CTkLabel(row, text=name, wraplength=210).pack(side='left', padx=5)
        else:
            self.details.pack_forget()
            self.note.configure(text='Open at Windows sign-in on any network.' if enabled else
                                'Open Conduit manually with its desktop or Start menu shortcut.')

    def add(self, name=None):
        try:
            self.names = validate_names(self.names + [self.entry.get() if name is None else name])
        except ValueError as error:
            self.status.configure(text=str(error))
            return
        self.entry.delete(0, 'end')
        self.refresh()

    def add_current(self):
        try:
            names = set(connected_ssids())
            if len(names) == 1:
                self.add(names.pop().decode('utf-8'))
                return
        except (OSError, UnicodeError):
            pass
        self.status.configure(text='Could not identify one connected Wi-Fi network. Enter its name above.')

    def remove(self, name):
        self.names.remove(name)
        self.refresh()

    def submit(self):
        mode = 'manual'
        if self.enabled.get():
            mode = 'enable' if self.choice.get() == 'Always' else 'wifi'
        if mode == 'wifi' and (not self.names or self.entry.get()):
            self.status.configure(text='Press + to add a network or clear the unfinished entry.')
            return
        if self.finish:
            self.finish(mode, self.names)
            return
        result = installed_startup(mode, networks=self.names)
        if result == 5:
            self.status.configure(text='Open Conduit as administrator to save startup changes.')
        elif result == 0:
            self.status.configure(text='Saved')
        else:
            self.status.configure(text='Could not save. Check Windows Task Scheduler and try again.')


def setup_dialog():
    ctk.set_appearance_mode('dark')
    root = ctk.CTk()
    install_keyboard_navigation(root)
    icon = Path(__file__).parent / 'assets' / 'app_icon.ico'
    if icon.is_file():
        root.after(250, lambda: root.iconbitmap(str(icon)))
    root.title('Conduit Setup · Startup')
    root.geometry('460x520')
    result = ('manual', [])

    def finish(mode, names):
        nonlocal result
        result = mode, names
        root.destroy()

    StartupPanel(root, finish=finish).pack(fill='both', expand=True, padx=12, pady=12)
    root.lift()
    root.mainloop()
    return result
