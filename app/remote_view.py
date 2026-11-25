"""Server-primary viewer and map lifecycle, owned by the Tk GUI thread."""
import logging
import math
import threading
import tkinter as tk
from PIL import ImageTk

from app.error_codes import REMOTE_VIDEO_UNAVAILABLE
from app.debug_log_exchange import win32_cursor_info, win32_window_rect
from app.input_router import RemoteClient, Transitioning
from app.remote_video import ServerVideoReceiver
from app.remote_map import map_bounds, cursor_near_map, render_map
from app.topology_editor import SERVER_COLOR, CLIENT_COLORS
from app.windows_map_overlay import WindowsMapOverlay

logger = logging.getLogger(__name__)


class RemoteView:
    def __init__(self, gui, server, primary):
        self.gui, self.server = gui, server
        self._timer = None
        self._map_key = None
        self._shown_selection = None
        self._cursor = None
        self._returning = False
        self._photo = None
        self.viewer_cursor = 'arrow'
        from app.windows_cursor_overlay import WindowsCursorOverlay
        self.cursor_fallback = WindowsCursorOverlay()
        self.map_window = WindowsMapOverlay()
        overlay = gui.overlay
        overlay.attributes('-alpha', 1.0)
        overlay.config(cursor='arrow')
        self.canvas = tk.Canvas(overlay, bg='black', highlightthickness=0, borderwidth=0, cursor='arrow')
        self.canvas.pack(fill='both', expand=True)
        # Default Tk bindtags propagate Canvas input to the existing Toplevel
        # handlers. Binding twice would duplicate clicks and wheel events.
        overlay.update_idletasks()
        self.set_primary(primary)
        self.receiver = ServerVideoReceiver(
            server, self.viewport,
            viewport_hwnd=self.canvas.winfo_id(),
        )
        self._timer = gui.after(25, self._tick)

    def _set_viewer_cursor(self, cursor):
        if cursor != self.viewer_cursor:
            receiver = self.__dict__.get('receiver')
            native_active = receiver.is_native_active() if receiver is not None and hasattr(receiver, 'is_native_active') else None
            cif = receiver.cursor_in_frame() if receiver is not None and hasattr(receiver, 'cursor_in_frame') else None
            logger.info('[cursor] Viewer policy %s -> %s', self.viewer_cursor, cursor)
            logger.info(
                '[diag][cursor-policy] %s -> %s native_active=%s cursor_in_frame=%s win_cursor_info=%s',
                self.viewer_cursor,
                cursor,
                native_active,
                cif,
                win32_cursor_info(),
            )
            self.gui.overlay.config(cursor=cursor)
            self.canvas.config(cursor=cursor)
            self.viewer_cursor = cursor

    def set_primary(self, primary):
        self.primary = primary
        self.viewport = (primary.right - primary.left, primary.bottom - primary.top)
        self.bounds = map_bounds((primary.left, primary.top, primary.right, primary.bottom))
        self._map_key = None
        self._shown_selection = None
        self._cursor = None
        self.canvas.delete('all')
        self._set_viewer_cursor('arrow')
        receiver = getattr(self, 'receiver', None)
        if receiver is not None:
            receiver.viewport = self.viewport
            receiver.resize(*self.viewport)
        import win32con
        import win32gui
        from app.input_geometry import work_area_geometry
        if isinstance(self.gui.overlay, tk.Misc):
            tk.Toplevel.wm_geometry(
                self.gui.overlay,
                work_area_geometry((primary.left, primary.top, primary.right, primary.bottom)),
            )
        hwnd = win32gui.GetAncestor(self.gui.overlay.winfo_id(), win32con.GA_ROOT)
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, primary.left, primary.top,
                             *self.viewport, win32con.SWP_NOACTIVATE)
        self.gui.overlay_center_x, self.gui.overlay_center_y = self.viewport[0] // 2, self.viewport[1] // 2
        try:
            ov_winfo = (
                self.gui.overlay.winfo_rootx(),
                self.gui.overlay.winfo_rooty(),
                self.gui.overlay.winfo_width(),
                self.gui.overlay.winfo_height(),
            )
        except Exception:
            ov_winfo = None
        try:
            cv_winfo = (
                self.canvas.winfo_rootx(),
                self.canvas.winfo_rooty(),
                self.canvas.winfo_width(),
                self.canvas.winfo_height(),
            )
        except Exception:
            cv_winfo = None
        try:
            tk_scaling = self.gui.overlay.tk.call('tk', 'scaling')
        except Exception:
            tk_scaling = None
        logger.info(
            '[diag][remote-view] set_primary primary=(%s,%s,%s,%s) viewport=%s '
            'overlay_winfo=%s overlay_winrect=%s canvas_winfo=%s tk_scaling=%s',
            primary.left,
            primary.top,
            primary.right,
            primary.bottom,
            self.viewport,
            ov_winfo,
            win32_window_rect(hwnd),
            cv_winfo,
            tk_scaling,
        )

    def close(self):
        fallback = getattr(self, 'cursor_fallback', None)
        if fallback is not None:
            fallback.stop()
        if self._timer is not None:
            self.gui.after_cancel(self._timer)
            self._timer = None
        self.receiver.stop()
        self.map_window.close()
        self.canvas.destroy()
        self.gui.overlay.config(cursor='none')
        self.gui.overlay.attributes('-alpha', .01)

    def _tick(self):
        self._timer = None
        if self.gui.server is not self.server:
            return
        try:
            self._update()
        except Exception as error:
            logger.warning('Remote viewer failed (%s)', type(error).__name__)
            self._restore_local(reason=f'exception:{type(error).__name__}')
        self._timer = self.gui.after(25, self._tick)

    def _restore_local(self, reason='stalled'):
        if self._returning:
            return
        self._returning = True
        router = getattr(self.server, 'input_router', None)
        receiver = getattr(self, 'receiver', None)
        native_receiver = getattr(receiver, '_native_receiver', None) if receiver is not None else None
        stats = None
        if native_receiver is not None and hasattr(native_receiver, 'get_stats'):
            try:
                stats = native_receiver.get_stats()
            except Exception:
                stats = None
        logger.info(
            '[diag][return-view] _restore_local reason=%s router_state=%s native_active=%s '
            'cursor_in_frame=%s last_frame_at=%.3f started_at=%.3f stats=%s',
            reason,
            getattr(router, 'state', None),
            receiver.is_native_active() if receiver is not None and hasattr(receiver, 'is_native_active') else None,
            receiver.cursor_in_frame() if receiver is not None and hasattr(receiver, 'cursor_in_frame') else None,
            getattr(receiver, 'last_frame_at', 0.0) or 0.0,
            getattr(receiver, 'started_at', 0.0) or 0.0,
            stats,
        )
        fallback = getattr(self, 'cursor_fallback', None)
        if fallback is not None:
            fallback.stop()
        self.canvas.delete('all')
        self._set_viewer_cursor('arrow')
        self.gui.hide_overlay()
        self.gui._set_status(
            'Status: Remote video unavailable. Returned to Server display.',
            'orange',
            error_code=REMOTE_VIDEO_UNAVAILABLE,
            client_name=getattr(getattr(self, "client", None), "windows_name", None),
            client_specific=True,
        )
        threading.Thread(target=self.server._return_cursor_to_server,
                         name='remote-video-return', daemon=True).start()

    def _update(self):
        import win32gui
        topology = getattr(self.server, 'active_topology', None)
        router = getattr(self.server, 'input_router', None)
        state = None if router is None else router.state
        remote = state if isinstance(state, RemoteClient) else None
        if remote is not None:
            if self.receiver.stalled():
                self._restore_local()
                return
            if self._returning:
                return
            if remote != self._shown_selection:
                self._shown_selection = remote
                self.canvas.delete('all')
                self._photo = None
                self._cursor = None
                self._set_viewer_cursor('arrow')
            if (not self.gui.overlay_active
                    or self.gui.__dict__.get('_remote_overlay_handoff') != remote.handoff_id):
                self.gui.show_overlay()
            if self.receiver.is_native_active():
                self._set_viewer_cursor(
                    'none' if self.receiver.cursor_in_frame() is True else 'arrow')
            else:
                frame = self.receiver.take_frame()
                if frame is not None and frame[0] == remote:
                    _, image, (x, y), cursor = frame
                    self._photo = ImageTk.PhotoImage(image, master=self.canvas)
                    self.canvas.delete('video')
                    self.canvas.create_image(x, y, image=self._photo, anchor='nw', tags='video')
                    # JPEG capture already draws the actual Client cursor.
                    self._set_viewer_cursor('none' if image.info.get('conduit_cursor_in_frame', True) else 'arrow')
                    if (isinstance(cursor, (list, tuple)) and len(cursor) == 2
                            and all(type(v) in (int, float) and math.isfinite(v) for v in cursor)):
                        self._cursor = (self.primary.left + x + cursor[0] * image.width,
                                        self.primary.top + y + cursor[1] * image.height)
            active = (remote.machine_id, remote.display_id)
            fallback = getattr(self, 'cursor_fallback', None)
            if fallback is not None:
                want_running = self.viewer_cursor == 'arrow'
                if want_running:
                    fallback.start()
                else:
                    fallback.stop()
                if self.__dict__.get('_diag_fallback_running') != want_running:
                    self._diag_fallback_running = want_running
                    logger.info(
                        '[diag][cursor-fallback-server] running=%s viewer_cursor=%s native_active=%s cursor_in_frame=%s',
                        want_running,
                        self.viewer_cursor,
                        self.receiver.is_native_active() if hasattr(self.receiver, 'is_native_active') else None,
                        self.receiver.cursor_in_frame() if hasattr(self.receiver, 'cursor_in_frame') else None,
                    )
            cursor = self._cursor or win32gui.GetCursorPos()
        elif isinstance(state, Transitioning):
            return  # Keep the preceding image until ownership is acknowledged.
        else:
            self._returning = False
            fallback = getattr(self, 'cursor_fallback', None)
            if fallback is not None:
                fallback.stop()
            self._shown_selection = None
            self._cursor = None
            self._set_viewer_cursor('arrow')
            if self.gui.overlay_active:
                self.gui.hide_overlay()
            cursor = win32gui.GetCursorPos()
            active = None
            if topology is not None:
                for placed in topology.machines:
                    if placed.group.machine_id == topology.server_id:
                        for display in placed.group.displays:
                            r = display.rect
                            if r.left <= cursor[0] < r.right and r.top <= cursor[1] < r.bottom:
                                active = (topology.server_id, display.display_id)
        if topology is None:
            self.map_window.hide()
            return
        # Use only present machines; saved positions for disconnected peers stay in preferences.
        sessions = {s.peer_identity: s for s in self.server.session_registry.ready_sessions()}
        cells = []
        for placed in topology.machines:
            machine_id = placed.group.machine_id
            if machine_id == topology.server_id:
                color = SERVER_COLOR
            elif machine_id in sessions:
                color = sessions[machine_id].color or CLIENT_COLORS[0]
            else:
                continue
            for cell in placed.group.cells:
                cells.append((machine_id, cell.display_id, placed.x + cell.x, placed.y + cell.y, color))
        key = (tuple(cells), active)
        if key != self._map_key:
            image = render_map(cells, active, self.bounds[2])
            self.map_window.update(image, self.bounds[:2])
            self._map_key = key
        if cursor is not None and cursor_near_map(cursor, self.bounds):
            self.map_window.hide()
        else:
            self.map_window.show()
