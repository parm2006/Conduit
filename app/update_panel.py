"""Tk update controls; network workers communicate through a queue."""
import logging
import queue
import threading
from tkinter import messagebox
import customtkinter as ctk

from app.updater import check_for_updates, download_update, can_install, launch_installer, verified_installer
from app.version import PRODUCT_VERSION

logger = logging.getLogger(__name__)


class UpdatePanel(ctk.CTkFrame):
    def __init__(self, parent, *, on_close, on_available=None, on_status=None):
        super().__init__(parent, fg_color='transparent')
        self.on_close = on_close
        self.on_available = on_available
        self.on_status = on_status
        self.busy = False
        self.update = None
        self.download = None
        self.results = queue.Queue()
        self.timer = None
        self._notify_status('unknown')
        ctk.CTkLabel(self, text=f'Conduit {PRODUCT_VERSION}', font=('Segoe UI', 16, 'bold')).pack(pady=(12, 0))
        channel = 'Preview and stable releases' if '-' in PRODUCT_VERSION else 'Stable releases'
        ctk.CTkLabel(self, text=channel, text_color='#bdbdbd').pack()
        self.status = ctk.CTkLabel(self, text='Check for a newer version.', wraplength=290)
        self.status.pack(pady=6)
        self.action = ctk.CTkButton(self, text='Check for updates', command=self.check)
        self.action.pack(pady=(4, 6))
        self.force_action = ctk.CTkButton(
            self,
            text='Force update',
            fg_color='transparent',
            border_width=1,
            command=self.force_update,
        )
        self.force_action.pack(pady=(0, 14))
        # Check on the next Tk turn in every build; installation eligibility
        # only gates the existing install controls, never update discovery.
        self.timer = self.after(0, self.check)

    def _notify_status(self, state):
        if self.on_status is not None:
            self.on_status(state, self.update is not None)

    def _start(self, operation, work):
        if self.busy:
            return
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        self.busy = True
        self._notify_status('checking' if operation == 'check' else 'downloading')
        self.action.configure(state='disabled')
        self.force_action.configure(state='disabled')
        if operation == 'check':
            busy_text = 'Checking GitHub…'
        elif operation == 'force':
            busy_text = 'Fetching and verifying latest release…'
        else:
            busy_text = 'Downloading and verifying…'
        self.status.configure(text=busy_text)

        def worker():
            try:
                self.results.put((operation, work(), None))
            except Exception as error:
                logger.warning('Update %s failed (%s)', operation, type(error).__name__)
                self.results.put((operation, None, error))

        threading.Thread(target=worker, name='conduit-update', daemon=True).start()
        self.timer = self.after(100, self._poll)

    def check(self):
        self._start('check', check_for_updates)

    def force_update(self):
        def work():
            release = check_for_updates(allow_same_version=True)
            if release is None:
                return None
            return release, download_update(release)

        self._start('force', work)

    def _download(self):
        update = self.update

        def work():
            same = update is not None and update.version == PRODUCT_VERSION
            fresh = check_for_updates(allow_same_version=same) or update
            return fresh, download_update(fresh)

        self._start('download', work)

    def _poll(self):
        self.timer = None
        try:
            operation, result, error = self.results.get_nowait()
        except queue.Empty:
            self.timer = self.after(100, self._poll)
            return
        self.busy = False
        self.action.configure(state='normal')
        self.force_action.configure(state='normal')
        if error:
            self._notify_status('error')
            action_label = 'download' if operation == 'force' else operation
            self.status.configure(text=f'Could not {action_label} the update. Check your connection and try again.')
            self.action.configure(text='Check again', command=self.check)
        elif operation == 'check':
            self.update, self.download = result, None
            self._notify_status('current' if result is None else 'available')
            if result is None:
                self.status.configure(text='You have the latest version for this channel.')
                self.action.configure(text='Check again', command=self.check)
            else:
                prefix = 'Critical update · ' if getattr(result, 'critical', False) else ''
                self.status.configure(text=f'{prefix}Conduit {result.version} is available.')
                self.action.configure(text='Download update', command=self._download)
                if self.on_available is not None:
                    self.on_available(result.version)
        elif operation == 'force':
            if result is None:
                self.update, self.download = None, None
                self._notify_status('current')
                self.status.configure(text='No release is available for this channel.')
                self.action.configure(text='Check again', command=self.check)
            else:
                self.update, self.download = result
                self._notify_status('downloaded')
                if can_install():
                    self.status.configure(
                        text=f'Conduit {self.update.version} verified. Installing will close Conduit and disconnect active sessions.'
                    )
                    self.action.configure(text='Install update', command=self._install)
                else:
                    self.status.configure(
                        text=f'Download verified: {self.download.path}\nClose Conduit and run Setup to install. In-app installation requires an installed copy.'
                    )
                    self.action.configure(text='Check again', command=self.check)
        else:
            if isinstance(result, tuple):
                self.update, download = result
            else:
                download = result
            self.download = download
            self._notify_status('downloaded')
            if can_install():
                self.status.configure(text='Download verified. Installing will close Conduit and disconnect active sessions.')
                self.action.configure(text='Install update', command=self._install)
            else:
                self.status.configure(text=f'Download verified: {download.path}\nClose Conduit and run Setup to install. In-app installation requires an installed copy.')
                self.action.configure(text='Check again', command=self.check)

    def _install(self):
        if not messagebox.askyesno('Update Conduit', 'Close Conduit and disconnect active sessions to run the update installer?', parent=self):
            return
        try:
            verified_installer(self.download)
            launch_installer(self.download)
        except Exception as error:
            self._notify_status('error')
            logger.warning('Update installation failed (%s)', type(error).__name__)
            self.status.configure(text='Could not start the verified installer. Check for updates and download again.')
            self.action.configure(text='Check again', command=self.check)
            return
        self.on_close()

    def destroy(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        super().destroy()
