"""Persistent Updates page and a shared, keyboard-accessible status shortcut."""
import tkinter
import webbrowser

from app.startup_panel import StartupPanel

import customtkinter as ctk

from app.update_panel import UpdatePanel


class UpdateNavigation(ctk.CTkFrame):
    def __init__(self, parent, roles, *, on_close, on_available=None):
        super().__init__(roles, fg_color='transparent')
        self.roles = roles
        self.page = ctk.CTkFrame(parent)
        self.page.grid(row=0, column=0, padx=20, pady=20, sticky='nsew')
        self.page.grid_remove()
        self.back = tkinter.Button(
            self.page, text='Back to Server / Client', command=self.go_back,
            takefocus=True, relief='flat', bg='#2b2b2b', fg='white',
            activebackground='#404040', activeforeground='white', padx=8, pady=5,
        )
        self.back.bind('<Return>', lambda event: self.back.invoke())
        self.back.pack(anchor='w', padx=12, pady=12)
        # CTk draws the icon without the native button's dotted focus rectangle.
        self.button = ctk.CTkButton(
            self, command=self.show, text='⚙', width=42, height=34,
            fg_color='#404040', hover_color='#505050', text_color='#a0a0a0',
            font=('Segoe UI', 18), corner_radius=0,
        )
        self.button._canvas.configure(takefocus=True)
        self.notification = ctk.CTkLabel(
            self, text='•', text_color='#f4cc58', width=8, height=8,
            font=('Segoe UI', 12), fg_color='#404040',
        )
        self.description = tkinter.StringVar(master=self)
        self.button.pack(side='right')
        self.button.bind('<Return>', lambda event: self.button.invoke())
        self.button.bind('<space>', lambda event: self.button.invoke())
        self.place(relx=1, rely=1, anchor='se', x=-12, y=-12)
        self.panel = UpdatePanel(
            self.page, on_close=on_close, on_available=on_available,
            on_status=self._status_changed,
        )
        self.menu = ctk.CTkFrame(self.page, fg_color='transparent')
        self.menu.pack(fill='both', expand=True, padx=12)
        ctk.CTkLabel(self.menu, text='Settings', font=('Segoe UI', 22, 'bold')).pack(anchor='w', pady=12)
        browser = ctk.CTkFrame(self.page, fg_color='transparent')
        ctk.CTkLabel(browser, text='Browser handoff', font=('Segoe UI', 20, 'bold')).pack(pady=12)
        ctk.CTkLabel(browser, wraplength=275, justify='left', text=(
            'Chrome preview requires the extension and a registered local helper on each PC. '
            'Use the guide to set up both ends and check the connection.'
        )).pack(padx=12, pady=12)
        ctk.CTkButton(browser, text='Open setup guide ↗', command=lambda: webbrowser.open(
            'https://github.com/parm2006/Conduit/blob/e1b8fdd182ea7e6c7e57ec26a903e21a7b21dcc1/docs/chrome-handoff.md'
        )).pack(pady=10)
        self.sections = {'Startup': StartupPanel(self.page), 'Browser handoff': browser, 'Updates': self.panel}
        self.categories = {}
        self.active = None
        for title in self.sections:
            button = ctk.CTkButton(self.menu, text=title + '   ›', anchor='w', height=44,
                                   command=lambda key=title: self.open_section(key))
            button.pack(fill='x', pady=4)
            self.categories[title] = button
        ctk.CTkLabel(self.menu, textvariable=self.description).pack(anchor='w', padx=5)

    def open_section(self, title):
        self.menu.pack_forget()
        self.active = self.sections[title]
        self.active.pack(fill='both', expand=True)
        self.back.configure(text='Back to Settings')
        self.back.focus_set()

    def go_back(self):
        if self.active is None:
            self.hide()
            return
        self.active.pack_forget()
        self.active = None
        self.menu.pack(fill='both', expand=True, padx=12)
        self.back.configure(text='Back to Server / Client')

    def _status_changed(self, state, available):
        labels = {
            'unknown': '? Updates: not checked',
            'checking': '? Checking updates',
            'current': '✓ Updates',
            'available': '! Update available',
            'downloading': '! Downloading update',
            'downloaded': '! Update verified',
            'error': '! Update failed' if available else '? Update check failed',
        }
        self.description.set(labels[state])
        color = '#228b22' if state == 'current' else '#f4cc58' if available else '#a0a0a0'
        self.button.configure(
            text='⚙',
            text_color=color,
        )

        if available:
            self.notification.place(relx=1, x=-3, y=1, anchor='ne')
        else:
            self.notification.place_forget()

    def show(self):
        self.roles.grid_remove()
        self.page.grid()
        self.back.focus_set()

    def hide(self):
        self.page.grid_remove()
        self.roles.grid()
        self.button.focus_set()
