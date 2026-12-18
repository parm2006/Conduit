"""Server-primary viewer and map lifecycle, owned by the Tk GUI thread."""
import logging
import math
import threading
import tkinter as tk
from PIL import ImageTk

from app.error_codes import REMOTE_VIDEO_UNAVAILABLE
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
        self._pointer_style = None
        self._photo = None
        self._status_badge = None
        self._reconnecting = False
        self.map_window = WindowsMapOverlay()
        overlay = gui.overlay
        overlay.attributes('-alpha', 1.0)
        overlay.config(cursor='arrow')
        self.canvas = tk.Canvas(overlay, bg='black', highlightthickness=0, borderwidth=0, cursor='arrow')
        self.canvas.pack(fill='both', expand=True)
        # A flip-model Direct3D swap chain owns its HWND. Tk drawing on that
        # same HWND can remain invisible even after a JPEG is decoded.
        self.native_surface = tk.Frame(overlay, bg='black', borderwidth=0, cursor='arrow')
        self.native_surface.place(x=0, y=0, relwidth=1, relheight=1)
        self.native_surface.lower(self.canvas)
        self._native_visible = False

        def _on_native_configure(event):
            if event.width > 1 and event.height > 1:
                receiver = getattr(self, 'receiver', None)
                if receiver is not None:
                    receiver.resize(event.width, event.height)

        self.native_surface.bind('<Configure>', _on_native_configure)
        # Default Tk bindtags propagate Canvas input to the existing Toplevel
        # handlers. Binding twice would duplicate clicks and wheel events.
        overlay.update_idletasks()
        self.set_primary(primary)
        self.receiver = ServerVideoReceiver(
            server, self.viewport,
            viewport_hwnd=self.native_surface.winfo_id(),
        )
        self._timer = gui.after(25, self._tick)

    def set_primary(self, primary):
        self.primary = primary
        self.viewport = (primary.right - primary.left, primary.bottom - primary.top)
        self.bounds = map_bounds((primary.left, primary.top, primary.right, primary.bottom))
        self._map_key = None
        self._shown_selection = None
        self._cursor = None
        self.canvas.delete('all')
        from app.input_geometry import set_physical_toplevel_rect
        set_physical_toplevel_rect(
            self.gui.overlay,
            (primary.left, primary.top, primary.right, primary.bottom),
        )
        receiver = getattr(self, 'receiver', None)
        if receiver is not None:
            receiver.viewport = self.viewport
            receiver.resize(*self.viewport)
        self.gui.overlay_center_x, self.gui.overlay_center_y = self.viewport[0] // 2, self.viewport[1] // 2

    def close(self):
        if self._timer is not None:
            self.gui.after_cancel(self._timer)
            self._timer = None
        self.receiver.stop()
        self.map_window.close()
        badge = getattr(self, '_status_badge', None)
        if badge is not None:
            try:
                badge.destroy()
            except Exception:
                pass
            self._status_badge = None
        if hasattr(self, 'native_surface'):
            self.native_surface.destroy()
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
            self._restore_local()
        self._timer = self.gui.after(25, self._tick)

    def _restore_local(self):
        if self._returning:
            return
        self._returning = True
        self.canvas.delete('all')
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

    def _set_pointer(self, client_cursor):
        style = 'none' if client_cursor else 'arrow'
        if style != self._pointer_style:
            self.gui.overlay.config(cursor=style)
            self.canvas.config(cursor=style)
            if hasattr(self, 'native_surface'):
                self.native_surface.config(cursor=style)
            self._pointer_style = style

    def _show_native(self, visible):
        if visible != self._native_visible:
            native_surface = getattr(self, 'native_surface', None)
            if native_surface is not None:
                if visible:
                    native_surface.lift(self.canvas)
                    badge = getattr(self, '_status_badge', None)
                    if badge is not None:
                        badge.lift()
                else:
                    native_surface.lower(self.canvas)
            self._native_visible = visible

    def _set_reconnecting(self, reconnecting):
        if reconnecting == getattr(self, '_reconnecting', False):
            return
        self._reconnecting = reconnecting
        overlay = getattr(getattr(self, 'gui', None), 'overlay', None)
        if reconnecting:
            if overlay is not None and getattr(self, '_status_badge', None) is None:
                try:
                    badge = tk.Label(
                        overlay,
                        text='Reconnecting video...',
                        bg='#1f2937',
                        fg='#f9fafb',
                        font=('Segoe UI', 9),
                        padx=10,
                        pady=4,
                        borderwidth=0,
                    )
                    badge.place(relx=0.5, y=14, anchor='n')
                    self._status_badge = badge
                except Exception:
                    pass
        else:
            badge = getattr(self, '_status_badge', None)
            if badge is not None:
                try:
                    badge.destroy()
                except Exception:
                    pass
                self._status_badge = None

    def _update(self):
        import win32gui
        topology = getattr(self.server, 'active_topology', None)
        router = getattr(self.server, 'input_router', None)
        state = None if router is None else router.state
        remote = state if isinstance(state, RemoteClient) else None
        if remote is not None:
            if self._returning:
                return
            # Never kick the user back to Server view on transient video stalls.
            # Keep the last presented frame visible and input forwarding active.
            self._set_reconnecting(bool(self.receiver.stalled()))
            if remote != self._shown_selection:
                self._show_native(False)
                self._shown_selection = remote
                self.canvas.delete('all')
                self._photo = None
                self._cursor = None
            if (not self.gui.overlay_active
                    or self.gui.__dict__.get('_remote_overlay_handoff') != remote.handoff_id):
                self.gui.show_overlay()
            if self.receiver.native_picture_ready(remote):
                self._show_native(True)
            else:
                frame = self.receiver.take_frame()
                if frame is not None and frame[0] == remote:
                    _, image, (x, y), cursor = frame
                    self._photo = ImageTk.PhotoImage(image, master=self.canvas)
                    self.canvas.delete('video')
                    self.canvas.create_image(x, y, image=self._photo, anchor='nw', tags='video')
                    self._show_native(False)
                    if (isinstance(cursor, (list, tuple)) and len(cursor) == 2
                            and all(type(v) in (int, float) and math.isfinite(v) for v in cursor)):
                        self._cursor = (self.primary.left + x + cursor[0] * image.width,
                                        self.primary.top + y + cursor[1] * image.height)
            self._set_pointer(self.receiver.show_client_cursor)
            active = (remote.machine_id, remote.display_id)
            cursor = (self._cursor if self.receiver.show_client_cursor else None) or win32gui.GetCursorPos()
        elif isinstance(state, Transitioning):
            return  # Keep the preceding image until ownership is acknowledged.
        else:
            self._returning = False
            self._shown_selection = None
            self._set_reconnecting(False)
            self._show_native(False)
            self._set_pointer(False)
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
