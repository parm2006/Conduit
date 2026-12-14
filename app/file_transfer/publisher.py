import logging
import queue
import sys
import threading
import time

import pythoncom
from pynput.keyboard import Controller as KeyboardController, Key
try:
    import win32event
except ImportError:  # pragma: no cover - non-Windows test environments
    win32event = None

from app.windows_virtual_files import (
    VirtualFile,
    VirtualFileSet,
    open_callback_stream,
    publish_virtual_files,
)
from app.file_transfer.explorer_session import ExplorerPasteSession
from app.file_transfer.status import TransferPhase
from app.safe_errors import error_name


logger = logging.getLogger(__name__)
_TERMINAL_OBSERVE_INTERVAL_S = 0.05
_TERMINAL_MSGWAIT_MAX_MS = 25


def _wait_for_com_messages(timeout_ms):
    if sys.platform == "win32" and win32event is not None:
        try:
            win32event.MsgWaitForMultipleObjects(
                [], False, max(1, int(timeout_ms)), win32event.QS_ALLINPUT
            )
            return
        except Exception:
            pass
    time.sleep(max(0.001, timeout_ms / 1000.0))


def _current_foreground_window():
    try:
        import win32gui

        hwnd = win32gui.GetForegroundWindow()
        return int(hwnd) if hwnd else None
    except Exception:
        return None


def clipboard_owner_interface(owner):
    if isinstance(owner, tuple) and len(owner) == 2:
        return owner[1]
    return owner


def capture_clipboard_owner(get_clipboard=pythoncom.OleGetClipboard):
    try:
        return get_clipboard()
    except pythoncom.com_error:
        return None


def restore_virtual_clipboard_owner(
    owner,
    previous_owner,
    is_current=pythoncom.OleIsCurrentClipboard,
    restore=pythoncom.OleSetClipboard,
):
    if not is_current(clipboard_owner_interface(owner)):
        return False
    restore(previous_owner)
    return True


def release_virtual_clipboard_owner(
    owner,
    is_current=pythoncom.OleIsCurrentClipboard,
    clear=lambda: pythoncom.OleSetClipboard(None),
):
    if not is_current(clipboard_owner_interface(owner)):
        return False
    clear()
    return True


def inject_paste_shortcut(keyboard, ctrl_key=Key.ctrl, paste_key="v"):
    try:
        keyboard.press(ctrl_key)
        keyboard.press(paste_key)
    finally:
        try:
            keyboard.release(paste_key)
        finally:
            keyboard.release(ctrl_key)


def build_virtual_file_set(manifest, receiver, on_stream_open=None):
    job_id = manifest["job_id"]
    files = []
    for item in manifest["items"]:
        relative_path = item["relative_path"]
        if item["item_type"] == "directory":
            files.append(VirtualFile(relative_path, 0, None, is_directory=True))
            continue

        size = item["size"]

        def open_stream(path=relative_path, stream_size=size):
            def record_open():
                receiver.record_stream_open(job_id, path)
                if on_stream_open is not None:
                    on_stream_open()

            return open_callback_stream(
                lambda offset, count: receiver.read_range(
                    job_id, path, offset, count
                ),
                stream_size,
                on_read=lambda offset, count, path=path: receiver.record_stream_read(
                    job_id, path, offset, count
                ),
                on_open=record_open,
                on_close=lambda path=path: receiver.record_stream_close(job_id, path),
            )

        files.append(VirtualFile(relative_path, size, None, open_stream=open_stream))
    return VirtualFileSet(files)


class VirtualPastePublisher:
    def __init__(
        self,
        publish=None,
        inject=None,
        release=None,
        capture=None,
        restore=None,
        keyboard_factory=None,
        explorer_start_timeout=15.0,
        session_factory=None,
        on_clipboard_change_begin=None,
        on_clipboard_change_end=None,
        clock=time.monotonic,
        stale_queue_timeout=2.0,
        foreground_window_getter=None,
    ):
        self._queue = queue.Queue()
        self._thread = None
        self._publish = publish or publish_virtual_files
        self._inject = inject or inject_paste_shortcut
        if restore is not None:
            self._capture = capture or capture_clipboard_owner
            self._restore = restore
            self._restore_after_accept = True
        else:
            self._capture = capture or (lambda: None)
            release_owner = release or release_virtual_clipboard_owner
            self._restore = lambda owner, previous: release_owner(owner)
            self._restore_after_accept = False
        self._keyboard_factory = keyboard_factory or KeyboardController
        self.explorer_start_timeout = float(explorer_start_timeout)
        self._session_factory = session_factory or ExplorerPasteSession.capture
        self._on_clipboard_change_begin = on_clipboard_change_begin
        self._on_clipboard_change_end = on_clipboard_change_end
        self._clock = clock
        self._stale_queue_timeout = float(stale_queue_timeout)
        if foreground_window_getter is not None:
            self._foreground_window_getter = foreground_window_getter
        elif session_factory is None and sys.platform == "win32":
            self._foreground_window_getter = _current_foreground_window
        else:
            self._foreground_window_getter = None
        self._owner = None
        self._owner_lock = threading.Lock()
        self._idle = threading.Condition()
        self._pending = 0
        self._allowing_edge_crossing = False

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def publish_and_paste(self, manifest, receiver):
        self.start()
        enqueued_at = self._clock()
        foreground_hwnd = self._get_foreground_window()
        with self._idle:
            self._pending += 1
        self._queue.put((manifest, receiver, enqueued_at, foreground_hwnd))

    def wait_until_idle(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._idle:
            while self._pending:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._idle.wait(remaining)
            return True

    @property
    def retained_owner_count(self):
        with self._owner_lock:
            return int(self._owner is not None)

    @property
    def has_pending_paste(self):
        with self._idle:
            return bool(self._pending and not self._allowing_edge_crossing)

    def _set_edge_crossing_allowed(self, allowed):
        with self._idle:
            self._allowing_edge_crossing = bool(allowed)

    def _get_foreground_window(self):
        if self._foreground_window_getter is None:
            return None
        try:
            return self._foreground_window_getter()
        except Exception:
            return None

    def _worker(self):
        pythoncom.OleInitialize()
        keyboard = self._keyboard_factory()
        try:
            while True:
                try:
                    manifest, receiver, enqueued_at, foreground_hwnd = self._queue.get(timeout=0.01)
                except queue.Empty:
                    pythoncom.PumpWaitingMessages()
                    continue
                try:
                    self._process(
                        manifest,
                        receiver,
                        keyboard,
                        enqueued_at=enqueued_at,
                        foreground_hwnd=foreground_hwnd,
                    )
                except Exception as error:
                    if not receiver.is_paste_terminal(manifest.get("job_id")):
                        self._report_failure(
                            receiver, manifest.get("job_id"), "ClipboardPublishFailed"
                        )
                        logger.error(
                            "Virtual paste worker failed (%s)", error_name(error)
                        )
                finally:
                    self._queue.task_done()
                    with self._idle:
                        self._pending -= 1
                        self._idle.notify_all()
        finally:
            pythoncom.CoUninitialize()

    def _process(
        self,
        manifest,
        receiver,
        keyboard,
        *,
        enqueued_at=None,
        foreground_hwnd=None,
    ):
        self._set_edge_crossing_allowed(False)
        job_id = manifest["job_id"]
        consumed = threading.Event()
        if receiver.is_paste_terminal(job_id):
            return False
        if (
            enqueued_at is not None
            and foreground_hwnd is not None
            and (self._clock() - enqueued_at) >= self._stale_queue_timeout
        ):
            current_hwnd = self._get_foreground_window()
            if current_hwnd is not None and current_hwnd != foreground_hwnd:
                logger.info(
                    "Cancelling stale queued file paste after focus change (job=%s)",
                    job_id,
                )
                receiver.cancel_job(job_id, "StaleQueuedPaste")
                return False
        session = self._session_factory(manifest)
        previous_owner = self._capture()

        def performed_drop(effect):
            session.record_performed_effect(effect)
            consumed.set()
            return receiver.record_performed_drop(job_id, effect)

        def stream_opened():
            session.record_stream_open()
            consumed.set()

        file_set = build_virtual_file_set(
            manifest, receiver, on_stream_open=stream_opened
        )
        owner = None
        accepted = False
        terminal = False
        suppress_internal_sequence = False
        try:
            notify = getattr(receiver, "notify_waiting_for_explorer", None)
            if callable(notify):
                notify(job_id)
            if self._on_clipboard_change_begin is not None:
                self._on_clipboard_change_begin()
            owner = self._publish(file_set, on_performed_drop=performed_drop)
            with self._owner_lock:
                self._owner = owner
            try:
                self._inject(keyboard)
            except Exception as error:
                self._report_failure(receiver, job_id, "PasteInjectionFailed")
                logger.error("Could not inject file paste (%s)", error_name(error))
                return False

            self._set_edge_crossing_allowed(True)
            deadline = time.monotonic() + self.explorer_start_timeout
            while not consumed.is_set():
                pythoncom.PumpWaitingMessages()
                if session.observe():
                    receiver.cancel_job(job_id, "ExplorerCancelled")
                if receiver.is_paste_terminal(job_id):
                    return False
                if session.decision_pending:
                    deadline = time.monotonic() + self.explorer_start_timeout
                if time.monotonic() >= deadline:
                    self._report_failure(receiver, job_id, "ExplorerStartTimeout")
                    return False
                consumed.wait(0.005)
            accepted = True
            outcome = self._wait_for_terminal(job_id, receiver, session)
            terminal = True
            return outcome is None or outcome.phase is TransferPhase.COMPLETED
        finally:
            self._set_edge_crossing_allowed(False)
            outcome = self._terminal_outcome(receiver, job_id)
            if outcome is not None:
                session.record_terminal(outcome.phase)
                if outcome.phase is TransferPhase.CANCELLED:
                    session.request_cancel()
            if owner is not None:
                suppress_internal_sequence = self._restore_owner(
                    owner, previous_owner,
                    retain=accepted and not terminal and outcome is None,
                )
            if (
                outcome is not None
                and outcome.phase is TransferPhase.CANCELLED
            ):
                session.cleanup_cancelled_empty_directories()
            if self._on_clipboard_change_end is not None:
                self._on_clipboard_change_end(suppress_internal_sequence)

    @classmethod
    def _wait_for_terminal(cls, job_id, receiver, session):
        waiting_notified = False
        last_observed = None
        while not receiver.is_paste_terminal(job_id):
            pythoncom.PumpWaitingMessages()
            now = time.perf_counter()
            if (
                last_observed is None
                or (now - last_observed) >= _TERMINAL_OBSERVE_INTERVAL_S
            ):
                last_observed = now
                if session.observe():
                    receiver.cancel_job(job_id, "ExplorerCancelled")
                elif session.decision_pending and not waiting_notified:
                    notify = getattr(receiver, "notify_waiting_for_explorer", None)
                    if callable(notify):
                        notify(job_id)
                    waiting_notified = True
                elif not session.decision_pending:
                    waiting_notified = False
            if receiver.is_paste_terminal(job_id):
                break
            remaining = _TERMINAL_OBSERVE_INTERVAL_S - (time.perf_counter() - last_observed)
            wait_ms = max(1, min(_TERMINAL_MSGWAIT_MAX_MS, int(remaining * 1000)))
            _wait_for_com_messages(wait_ms)
        return cls._terminal_outcome(receiver, job_id)

    @staticmethod
    def _terminal_outcome(receiver, job_id):
        query = getattr(receiver, "terminal_outcome", None)
        return None if query is None else query(job_id)

    def _restore_owner(self, owner, previous_owner, retain=False):
        with self._owner_lock:
            if self._owner is not owner:
                return False
            if retain and not self._restore_after_accept:
                return True
            attempts = 3 if not self._restore_after_accept else 1
            for attempt in range(attempts):
                try:
                    restored = self._restore(owner, previous_owner)
                except pythoncom.com_error as error:
                    if attempt + 1 < attempts:
                        time.sleep(0.05)
                        continue
                    logger.error(
                        "Could not retire clipboard after virtual paste (%s)",
                        error_name(error),
                    )
                    return False
                except Exception as error:
                    logger.error(
                        "Could not restore clipboard after virtual paste (%s)",
                        error_name(error),
                    )
                    return False
                if not retain:
                    self._owner = None
                return restored is not False

    @staticmethod
    def _report_failure(receiver, job_id, error_code):
        try:
            receiver.fail_paste(job_id, error_code)
        except Exception as error:
            logger.error(
                "Could not report virtual paste failure (%s)", error_name(error)
            )
