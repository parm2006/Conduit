"""Settings page and a shared, keyboard-accessible status shortcut."""
import math
import os
import tkinter
import webbrowser

from app.browser_handoff.packaging import extension_folder_path
from app.ip_panel import IPPanel
from app.video_panel import VideoPanel
from app.startup_panel import StartupPanel

import customtkinter as ctk
from PIL import Image, ImageDraw

from app.update_panel import UpdatePanel

UPDATE_AVAILABLE_COLOR = '#f4cc58'
UPDATE_CRITICAL_COLOR = '#f05252'
UPDATE_CURRENT_COLOR = '#42ce76'
UPDATE_UNKNOWN_COLOR = '#a0a0a0'


_SETTINGS_ICON_IMAGE = None


def _settings_icon():
    global _SETTINGS_ICON_IMAGE
    if _SETTINGS_ICON_IMAGE is None:
        image = Image.new('RGBA', (96, 96))
        draw = ImageDraw.Draw(image)
        points = []
        for tooth in range(8):
            for offset, radius in ((-.48, 35), (-.30, 35), (-.19, 46), (.19, 46), (.30, 35)):
                angle = (tooth + offset) * math.pi / 4
                points.append((48 + radius * math.cos(angle), 48 + radius * math.sin(angle)))
        draw.polygon(points, fill='#b8bcc2')
        draw.ellipse((34, 34, 62, 62), fill=(0, 0, 0, 0))
        _SETTINGS_ICON_IMAGE = image
    return ctk.CTkImage(light_image=_SETTINGS_ICON_IMAGE, size=(23, 23))


class _LazySectionMap:
    """Ordered mapping that builds Settings subpages only on first access."""

    def __init__(self, factories):
        self._factories = dict(factories)
        self._built = {}

    def __getitem__(self, key):
        if key not in self._built:
            self._built[key] = self._factories[key]()
        return self._built[key]

    def __iter__(self):
        return iter(self._factories)

    def __len__(self):
        return len(self._factories)

    def __contains__(self, key):
        return key in self._factories

    def keys(self):
        return self._factories.keys()

    def values(self):
        return [self[key] for key in self._factories]

    def items(self):
        return [(key, self[key]) for key in self._factories]

    def get(self, key, default=None):
        if key not in self._factories:
            return default
        return self[key]


class UpdateNavigation(ctk.CTkFrame):
    def __init__(
        self,
        parent,
        roles,
        *,
        on_close,
        on_available=None,
        status=None,
        on_activate_network=None,
        on_networks_changed=None,
    ):
        self.status = status
        self._on_activate_network = on_activate_network
        self._on_networks_changed = on_networks_changed
        super().__init__(roles, fg_color='transparent')
        self.roles = roles
        self.page = ctk.CTkFrame(parent)
        self.page.grid(row=0, column=0, padx=20, pady=20, sticky='nsew')
        self.page.grid_remove()
        self.back = ctk.CTkButton(self.page, text='Back', width=84, command=self.go_back,
                                  fg_color='#404040', hover_color='#505050')
        self.back._canvas.configure(takefocus=True)
        self.back.bind('<Return>', lambda event: (self.back.invoke(), "break")[1])
        self.back.bind('<space>', lambda event: (self.back.invoke(), "break")[1])
        self.back.pack(side='bottom', anchor='e', padx=12, pady=12)
        # CTk draws the icon without the native button's dotted focus rectangle.
        self.button = ctk.CTkButton(
            self, command=self.show, image=_settings_icon(), text='', width=42, height=34,
            fg_color='#404040', hover_color='#505050', text_color='#a0a0a0',
            font=('Segoe UI', 18), corner_radius=0,
        )
        self.button._canvas.configure(takefocus=True)
        self.notification = ctk.CTkFrame(self, width=8, height=8, corner_radius=4,
                                         fg_color=UPDATE_UNKNOWN_COLOR, bg_color='#404040')
        self.notification.bind('<Button-1>', lambda event: self.show())
        self.notification.place(relx=1, x=-3, y=2, anchor='ne')
        self.description = tkinter.StringVar(master=self)
        self.button.pack(side='right')
        self.notification.lift()
        self.button.bind('<Return>', lambda event: (self.button.invoke(), "break")[1])
        self.button.bind('<space>', lambda event: (self.button.invoke(), "break")[1])
        self.place(relx=1, rely=1, anchor='se', x=-12, y=-12)
        self.menu = ctk.CTkFrame(self.page, fg_color='transparent')
        self.menu.pack(fill='both', expand=True, padx=12)
        ctk.CTkLabel(self.menu, text='Settings', font=('Segoe UI', 22, 'bold')).pack(anchor='w', pady=12)
        self.panel = UpdatePanel(
            self.menu, on_close=on_close, on_available=on_available,
            on_status=self._status_changed,
        )
        self.panel.pack(fill='x', pady=(0, 12))
        self._browser_open_folder_button = None
        self._browser_copy_folder_button = None
        self._browser_guide_button = None
        self._browser_feedback = None
        self.sections = _LazySectionMap({
            'Configured networks': self._build_configured_networks_section,
            'Startup': lambda: StartupPanel(self.page),
            'Machine info': lambda: IPPanel(self.page, parent),
            'Remote video': lambda: VideoPanel(self.page),
            'Browser handoff': self._build_browser_section,
        })
        self.categories = {}
        self.active = None
        for title in self.sections:
            button = ctk.CTkButton(self.menu, text=title + '   ›', anchor='w', height=38,
                                   command=lambda key=title: self.open_section(key))
            button.pack(fill='x', pady=3)
            self.categories[title] = button

    def _build_configured_networks_section(self):
        from app.configured_networks_panel import ConfiguredNetworksPanel

        def _activate(network):
            self.hide()
            if callable(self._on_activate_network):
                self._on_activate_network(network)

        return ConfiguredNetworksPanel(
            self.page,
            on_activate_network=_activate,
            on_networks_changed=self._on_networks_changed,
        )

    def _build_browser_section(self):
        browser = ctk.CTkFrame(self.page, fg_color='transparent')
        ctk.CTkLabel(browser, text='Browser handoff', font=('Segoe UI', 20, 'bold')).pack(pady=(12, 8))
        ctk.CTkLabel(browser, wraplength=280, justify='left', text=(
            'Conduit Setup installs and registers the local Chrome/Edge helper automatically. '
            'Once per PC, open chrome://extensions, turn on Developer mode, click Load unpacked, '
            'and choose Conduit\'s extension folder.'
        )).pack(padx=12, pady=(0, 12))
        self._browser_open_folder_button = ctk.CTkButton(
            browser, text='Open extension folder', command=self._open_extension_folder
        )
        self._browser_open_folder_button.pack(pady=5)
        self._browser_copy_folder_button = ctk.CTkButton(
            browser, text='Copy folder path', command=self._copy_extension_folder
        )
        self._browser_copy_folder_button.pack(pady=5)
        self._browser_guide_button = ctk.CTkButton(browser, text='Open setup guide ↗', command=lambda: webbrowser.open(
            'https://github.com/parm2006/Conduit/blob/main/docs/chrome-handoff.md'
        ))
        self._browser_guide_button.pack(pady=5)
        self._browser_feedback = ctk.CTkLabel(browser, text='', wraplength=280, justify='left')
        self._browser_feedback.pack(padx=12, pady=(8, 0))
        return browser

    @property
    def browser_open_folder_button(self):
        _ = self.sections['Browser handoff']
        return self._browser_open_folder_button

    @property
    def browser_copy_folder_button(self):
        _ = self.sections['Browser handoff']
        return self._browser_copy_folder_button

    @property
    def browser_guide_button(self):
        _ = self.sections['Browser handoff']
        return self._browser_guide_button

    @property
    def browser_feedback(self):
        _ = self.sections['Browser handoff']
        return self._browser_feedback

    def open_section(self, title):
        self.menu.pack_forget()
        self.active = self.sections[title]
        self.active.pack(fill='both', expand=True)
        if isinstance(self.active, StartupPanel):
            self.active.reload()
        elif hasattr(self.active, 'reload') and self.active is self.sections.get('Configured networks'):
            self.active.reload()
        elif isinstance(self.active, IPPanel):
            self.active.start()
        self.back.focus_set()

    def go_back(self):
        if self.active is None:
            self.hide()
            return
        if isinstance(self.active, IPPanel):
            self.active.stop()
        self.active.pack_forget()
        self.active = None
        self.menu.pack(fill='both', expand=True, padx=12)
        self.back.focus_set()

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
        critical = available and getattr(self.panel.update, 'critical', False)
        self.description.set('! Critical update available' if critical and state == 'available' else labels[state])
        if available:
            color = UPDATE_CRITICAL_COLOR if critical else UPDATE_AVAILABLE_COLOR
        else:
            color = UPDATE_CURRENT_COLOR if state == 'current' else UPDATE_UNKNOWN_COLOR
        self.notification.configure(fg_color=color)

    def _open_extension_folder(self):
        folder = extension_folder_path()
        if not folder.is_dir():
            self.browser_feedback.configure(text='Extension folder was not found.')
            return
        try:
            os.startfile(str(folder))
            self.browser_feedback.configure(text='Opened extension folder.')
        except OSError:
            self.browser_feedback.configure(text='Could not open extension folder.')

    def _copy_extension_folder(self):
        folder = extension_folder_path()
        self.clipboard_clear()
        self.clipboard_append(str(folder))
        self.browser_feedback.configure(text='Copied extension folder path.')

    def show(self):
        self.roles.grid_remove()
        if self.status is not None:
            self.status.grid_remove()
        self.page.grid()
        self.back.focus_set()

    def hide(self):
        self.page.grid_remove()
        self.roles.grid()
        if self.status is not None:
            self.status.grid()
        self.button._canvas.focus_set()
