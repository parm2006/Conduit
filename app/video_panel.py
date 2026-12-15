"""Remote control display options, applied at the next cursor handoff."""
import customtkinter as ctk

from app.preferences import UserPreferences


class VideoPanel(ctk.CTkFrame):
    rates = {'Low bandwidth': 8000, 'Balanced': 14000, 'Detail': 22000}

    def __init__(self, parent):
        super().__init__(parent, fg_color='transparent')
        self.preferences = UserPreferences()
        client_cursor, bitrate = self.preferences.video_options()
        self._label('Remote video', 20)
        self._label('Cursor shown on the server', 15)
        self.pointer = ctk.CTkSegmentedButton(self, values=['Server cursor', 'Client cursor'],
                                              command=self._describe)
        self.pointer.pack(fill='x', padx=16, pady=6)
        self.pointer.set('Client cursor' if client_cursor else 'Server cursor')
        self.description = self._label('')
        self._label('Video quality', 15)
        self.quality = ctk.CTkSegmentedButton(self, values=list(self.rates), command=self._describe)
        self.quality.pack(fill='x', padx=16, pady=6)
        self.quality.set(next(key for key, value in self.rates.items() if value == bitrate))
        self.rate = self._label('')
        self.compatibility = ctk.CTkCheckBox(self, text='Compatibility mode (skip UDP)', command=self._describe)
        self.compatibility.pack(anchor='w', padx=16, pady=(8, 0))
        if self.preferences.video_compatibility():
            self.compatibility.select()
        self.status = self._label('')
        ctk.CTkButton(self, text='Save', command=self._save).pack(pady=8)
        self._describe()

    def _label(self, text, size=13):
        label = ctk.CTkLabel(self, text=text, font=('Segoe UI', size, 'bold' if size > 13 else 'normal'),
                             justify='left', wraplength=292, anchor='w')
        label.pack(fill='x', padx=16, pady=(12 if size > 13 else 4, 4))
        return label

    def _describe(self, *_):
        remote = self.pointer.get() == 'Client cursor'
        self.description.configure(text=(
            'See the pointer captured on the client. It moves with the video and may feel delayed.'
            if remote else 'See the local pointer immediately. It may move ahead of the client on a slow connection.'
        ))
        rate = self.rates[self.quality.get()] // 1000
        self.rate.configure(text=f'H.264 target of {rate} Mbps at up to 60 fps. Higher rates preserve detail but need more bandwidth.')
        compatible = bool(self.compatibility.get())
        self.quality.configure(state='disabled' if compatible else 'normal')
        if compatible:
            self.rate.configure(text='Send JPEG frames over the existing paired connection. Use this if video freezes or stays blank.')
        self.status.configure(text='Changes apply the next time you enter a client display.')

    def _save(self):
        try:
            self.preferences.save_video_options(self.pointer.get() == 'Client cursor', self.rates[self.quality.get()],
                                                bool(self.compatibility.get()))
        except OSError:
            self.status.configure(text='Could not save video settings.')
        else:
            self.status.configure(text='Saved. Move back to the server and enter the client display to apply.')
