"""Tk update controls; network workers communicate through a queue."""
import logging
import queue
import threading
import customtkinter as ctk

from app.startup import stop_installed_watcher_task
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
        if operation == 'check':
            self._notify_status('checking')
            busy_text = 'Checking GitHub…'
        elif operation == 'install':
            self._notify_status('downloaded')
            busy_text = 'Starting verified installer and closing Conduit…'
        elif operation == 'force':
            self._notify_status('downloading')
            busy_text = 'Downloading and installing latest release…' if can_install() else 'Fetching and verifying latest release…'
        else:
            self._notify_status('downloading')
            busy_text = 'Downloading and installing…' if can_install() else 'Downloading and verifying…'
        self.action.configure(state='disabled')
        self.force_action.configure(state='disabled')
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
        if error:
            self.action.configure(state='normal')
            self.force_action.configure(state='normal')
            self._notify_status('error')
            if operation == 'install':
                self.status.configure(text='Could not start the verified installer. Check for updates and try again.')
            else:
                action_label = 'download' if operation == 'force' else operation
                self.status.configure(text=f'Could not {action_label} the update. Check your connection and try again.')
            self.action.configure(text='Check again', command=self.check)
        elif operation == 'install':
            self.on_close()
        elif operation == 'check':
            self.action.configure(state='normal')
            self.force_action.configure(state='normal')
            self.update, self.download = result, None
            self._notify_status('current' if result is None else 'available')
            if result is None:
                self.status.configure(text='You have the latest version for this channel.')
                self.action.configure(text='Check again', command=self.check)
            else:
                prefix = 'Critical update · ' if getattr(result, 'critical', False) else ''
                if can_install():
                    self.status.configure(
                        text=f'{prefix}Conduit {result.version} is available. Updating closes Conduit and active sessions.'
                    )
                    self.action.configure(text='Download & install', command=self._download)
                else:
                    self.status.configure(text=f'{prefix}Conduit {result.version} is available.')
                    self.action.configure(text='Download update', command=self._download)
                if self.on_available is not None:
                    self.on_available(result.version)
        elif operation == 'force' and result is None:
            self.action.configure(state='normal')
            self.force_action.configure(state='normal')
            self.update, self.download = None, None
            self._notify_status('current')
            self.status.configure(text='No release is available for this channel.')
            self.action.configure(text='Check again', command=self.check)
        else:
            if isinstance(result, tuple):
                self.update, download = result
            else:
                download = result
            self.download = download
            self._notify_status('downloaded')
            if can_install():
                version_label = f'Conduit {self.update.version}' if self.update is not None else 'Download'
                self.status.configure(text=f'{version_label} verified. Closing Conduit and starting installer…')
                self._start('install', lambda d=download: self._stage_and_launch_installer(d))
            else:
                self.action.configure(state='normal')
                self.force_action.configure(state='normal')
                self.status.configure(
                    text=f'Download verified: {download.path}\nClose Conduit and run Setup to install. In-app installation requires an installed copy.'
                )
                self.action.configure(text='Check again', command=self.check)

    def _stage_and_launch_installer(self, download):
        verified_installer(download)
        launch_installer(download)
        try:
            stop_installed_watcher_task()
        except Exception:
            logger.debug('Could not stop network watcher before closing for update')
        return True

    def _install(self):
        try:
            self._stage_and_launch_installer(self.download)
        except Exception as error:
            self._notify_status('error')
            logger.warning('Update installation failed (%s)', type(error).__name__)
            self.status.configure(text='Could not start the verified installer. Check for updates and try again.')
            self.action.configure(text='Check again', command=self.check, state='normal')
            self.force_action.configure(state='normal')
            return False
        self.on_close()
        return True

    def destroy(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        super().destroy()
