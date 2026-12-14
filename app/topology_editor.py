from dataclasses import dataclass
from functools import lru_cache
import math

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk
import tkinter as tk

from app.display_topology import DraftTopology, PlacedMachine


CELL_SIZE = 40
SERVER_COLOR = "#8F99A8"
CLIENT_COLORS = ("#3B82F6", "#34D399", "#A855F7")
INVALID_COLOR = "#EF4444"


@lru_cache(maxsize=64)
def _render_cell_image(width, height, color, outline, outline_width=1, radius=6, scale=4):
    w = width * scale
    h = height * scale
    r = radius * scale
    ow = outline_width * scale

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        (ow // 2, ow // 2, w - 1 - ow // 2, h - 1 - ow // 2),
        radius=r,
        fill=color,
        outline=outline,
        width=ow,
    )
    return img.resize((width, height), Image.Resampling.LANCZOS)


def rounded_rectangle_points(left, top, right, bottom, radius=6, points_per_corner=8):
    r = radius
    pts = []
    corners = (
        (right - r, top + r, 270, 360),
        (right - r, bottom - r, 0, 90),
        (left + r, bottom - r, 90, 180),
        (left + r, top + r, 180, 270),
    )
    for cx, cy, start_deg, end_deg in corners:
        for i in range(points_per_corner + 1):
            theta = math.radians(start_deg + (end_deg - start_deg) * i / points_per_corner)
            pts.extend((cx + r * math.cos(theta), cy + r * math.sin(theta)))
    return pts


class _HoverTooltip:
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.window = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def set_text(self, text):
        self.text = str(text)
        if self.window is not None:
            self._hide()

    def _show(self, _event=None):
        if self.window is not None or not self.text:
            return
        window = tk.Toplevel(self.widget)
        window.wm_overrideredirect(True)
        try:
            window.attributes("-topmost", True)
        except tk.TclError:
            pass
        x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        window.wm_geometry(f"+{x}+{y}")
        tk.Label(
            window,
            text=self.text,
            background="#111827",
            foreground="#F9FAFB",
            relief="solid",
            borderwidth=1,
            padx=6,
            pady=3,
        ).pack()
        self.window = window

    def _hide(self, _event=None):
        window = self.window
        self.window = None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass


@dataclass(frozen=True)
class TopologyGridGeometry:
    width: int
    height: int
    columns: int = 7
    rows: int = 4

    def __post_init__(self):
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Grid dimensions must be positive")

    @staticmethod
    def _boundary(index, extent, count):
        return (index * extent + count // 2) // count

    @property
    def x_boundaries(self):
        return tuple(
            self._boundary(index, self.width, self.columns)
            for index in range(self.columns + 1)
        )

    @property
    def y_boundaries(self):
        return tuple(
            self._boundary(index, self.height, self.rows)
            for index in range(self.rows + 1)
        )

    @property
    def origin_column(self):
        return self.columns // 2

    @property
    def origin_row(self):
        return self.rows // 2

    def cell_bounds(self, logical_x, logical_y):
        column = self.origin_column + logical_x
        row = self.origin_row + logical_y
        return (
            self._boundary(column, self.width, self.columns),
            self._boundary(row, self.height, self.rows),
            self._boundary(column + 1, self.width, self.columns),
            self._boundary(row + 1, self.height, self.rows),
        )

    def event_grid(self, x, y):
        column = (int(x) * self.columns) // self.width
        row = (int(y) * self.rows) // self.height
        return column - self.origin_column, row - self.origin_row


@dataclass(frozen=True)
class TopologyCellView:
    machine_id: str
    display_id: str
    x: int
    y: int
    letter: str
    color: str
    movable: bool
    invalid: bool


class TopologyEditorState:
    def __init__(self, active, draft=None):
        self.active = active
        self.draft = draft or DraftTopology(active.server_id, active.machines)
        self.invalid_machine_ids = ()
        self._client_colors = {}
        for placed in active.machines:
            machine_id = placed.group.machine_id
            if machine_id != active.server_id:
                self._assign_client_color(machine_id)

    def add_client(self, group):
        if group.machine_id == self.draft.server_id:
            return False
        existing = next(
            (
                placed
                for placed in self.draft.machines
                if placed.group.machine_id == group.machine_id
            ),
            None,
        )
        if existing is not None:
            self.draft = DraftTopology(
                server_id=self.draft.server_id,
                machines=tuple(
                    PlacedMachine(group, placed.x, placed.y)
                    if placed is existing
                    else placed
                    for placed in self.draft.machines
                ),
            )
            self.invalid_machine_ids = ()
            return True
        saved = next(
            (
                placed
                for placed in self.active.machines
                if placed.group.machine_id == group.machine_id
            ),
            None,
        )
        if saved is not None:
            candidate = PlacedMachine(group, saved.x, saved.y)
            occupied = {
                cell
                for placed in self.draft.machines
                for cell in placed.occupied_cells
            }
            if occupied.isdisjoint(candidate.occupied_cells):
                self._assign_client_color(group.machine_id)
                self.draft = DraftTopology(
                    self.draft.server_id,
                    self.draft.machines + (candidate,),
                )
                self.invalid_machine_ids = ()
                return True
        placement = self.draft.find_auto_placement(group)
        if placement is None:
            return False
        self._assign_client_color(group.machine_id)
        self.draft = DraftTopology(
            server_id=self.draft.server_id,
            machines=self.draft.machines + (placement,),
        )
        self.invalid_machine_ids = ()
        return True

    def move_machine(self, machine_id, x, y):
        if machine_id == self.draft.server_id:
            return False
        found = False
        moved = []
        for placed in self.draft.machines:
            if placed.group.machine_id == machine_id:
                moved.append(PlacedMachine(placed.group, x=x, y=y))
                found = True
            else:
                moved.append(placed)
        if not found:
            return False
        self.draft = DraftTopology(self.draft.server_id, tuple(moved))
        self.invalid_machine_ids = ()
        return True

    def refresh_machine(self, group):
        refreshed = []
        found = False
        for placed in self.draft.machines:
            if placed.group.machine_id == group.machine_id:
                refreshed.append(PlacedMachine(group, placed.x, placed.y))
                found = True
            else:
                refreshed.append(placed)
        if not found:
            return False
        self.draft = DraftTopology(self.draft.server_id, tuple(refreshed))
        self.invalid_machine_ids = ()
        return True

    def apply(self):
        result = self.draft.validate()
        if result.is_valid:
            self.active = result.validated.activate(self.active.version + 1)
            self.invalid_machine_ids = ()
            return result
        invalid = {
            machine_id
            for issue in result.issues
            for machine_id in issue.machine_ids
            if machine_id != self.draft.server_id
        }
        self.invalid_machine_ids = tuple(sorted(invalid))
        return result

    def cancel(self):
        self.draft = DraftTopology(self.active.server_id, self.active.machines)
        self._ensure_draft_colors()
        self.invalid_machine_ids = ()

    def commit(self, active):
        self.active = active
        self.draft = DraftTopology(active.server_id, active.machines)
        self._ensure_draft_colors()
        self.invalid_machine_ids = ()

    def reconcile_draft(self, server_group, client_groups, placements=None):
        """Replace the draft from authoritative inventories without changing active."""
        if server_group.machine_id != self.active.server_id:
            raise ValueError("Server inventory identity does not match topology")
        placements = dict(placements or {})
        known_positions = {
            placed.group.machine_id: (placed.x, placed.y)
            for placed in self.active.machines
        }
        known_positions.update({
            placed.group.machine_id: (placed.x, placed.y)
            for placed in self.draft.machines
        })
        known_positions.update(placements)
        draft = DraftTopology(
            server_group.machine_id,
            (PlacedMachine(server_group, 0, 0),),
        )
        for group in client_groups:
            if group.machine_id == server_group.machine_id:
                continue
            position = known_positions.get(group.machine_id)
            if position is None:
                placed = draft.find_auto_placement(group)
                if placed is None:
                    continue
            else:
                placed = PlacedMachine(group, position[0], position[1])
            draft = DraftTopology(draft.server_id, draft.machines + (placed,))
        self.draft = draft
        self._ensure_draft_colors()
        self.invalid_machine_ids = ()
        return True

    def remove_clients_from_draft(self):
        self.draft = DraftTopology(
            self.draft.server_id,
            tuple(
                placed
                for placed in self.draft.machines
                if placed.group.machine_id == self.draft.server_id
            ),
        )
        self.invalid_machine_ids = ()

    def remove_client(self, machine_id):
        if machine_id == self.draft.server_id:
            return None
        removed = next(
            (
                placed
                for placed in self.draft.machines
                if placed.group.machine_id == machine_id
            ),
            None,
        )
        if removed is None:
            return None
        self.draft = DraftTopology(
            self.draft.server_id,
            tuple(
                placed
                for placed in self.draft.machines
                if placed.group.machine_id != machine_id
            ),
        )
        self.invalid_machine_ids = ()
        return removed

    def set_client_color(self, machine_id, color):
        if (
            machine_id == self.draft.server_id
            or not any(
                placed.group.machine_id == machine_id
                for placed in self.draft.machines
            )
        ):
            return False
        self._client_colors[machine_id] = color
        return True

    def client_color(self, machine_id):
        return self._client_colors[machine_id]

    def cell_views(self):
        self._ensure_draft_colors()
        views = []
        for placed in self.draft.machines:
            group = placed.group
            is_server = group.machine_id == self.draft.server_id
            color = (
                SERVER_COLOR
                if is_server
                else self._client_colors[group.machine_id]
            )
            letter = group.windows_name[:1].upper() or "?"
            for cell in group.cells:
                views.append(
                    TopologyCellView(
                        machine_id=group.machine_id,
                        display_id=cell.display_id,
                        x=placed.x + cell.x,
                        y=placed.y + cell.y,
                        letter=letter,
                        color=color,
                        movable=not is_server,
                        invalid=group.machine_id in self.invalid_machine_ids,
                    )
                )
        return tuple(views)

    def _assign_client_color(self, machine_id):
        if machine_id in self._client_colors:
            return
        visible_ids = {
            placed.group.machine_id
            for placed in self.draft.machines
            if placed.group.machine_id != self.draft.server_id
        }
        used = {
            color
            for cached_id, color in self._client_colors.items()
            if cached_id in visible_ids
        }
        self._client_colors[machine_id] = next(
            (color for color in CLIENT_COLORS if color not in used),
            CLIENT_COLORS[-1],
        )

    def _ensure_draft_colors(self):
        for placed in self.draft.machines:
            machine_id = placed.group.machine_id
            if machine_id != self.draft.server_id:
                self._assign_client_color(machine_id)


class TopologyEditor(ctk.CTkFrame):
    GRID_WIDTH = CELL_SIZE * 7
    GRID_HEIGHT = CELL_SIZE * 4
    APPLY_GLYPH = "✓"
    CANCEL_GLYPH = "✕"
    ACTION_BUTTON_WIDTH = 34

    def __init__(
        self,
        parent,
        active,
        draft=None,
        on_apply=None,
        on_cancel=None,
        on_rescan=None,
    ):
        super().__init__(
            parent,
            width=self.GRID_WIDTH,
            height=self.GRID_HEIGHT,
            fg_color="#0B111B",
            corner_radius=10,
        )
        self.grid_propagate(False)
        self.pack_propagate(False)
        self.state = TopologyEditorState(active, draft=draft)
        self.on_apply = on_apply
        self.on_cancel = on_cancel
        self.on_rescan = on_rescan
        self._action_mode = "apply"
        self._drag = None
        self._cell_photos = {}
        self.canvas = tk.Canvas(
            self,
            width=self.GRID_WIDTH,
            height=self.GRID_HEIGHT,
            background="#0B111B",
            highlightthickness=0,
        )
        self.canvas.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self.canvas.keyboard_layout = True
        self._keyboard_client = None
        self.canvas.bind("<FocusIn>", self._keyboard_select)
        self.canvas.bind("<FocusOut>", self._keyboard_clear)
        for key in ("Return", "space", "Left", "Right", "Up", "Down"):
            self.canvas.bind(f"<{key}>", self._keyboard_select)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<B1-Motion>", self._drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self._drag_end)
        self.apply_button = ctk.CTkButton(
            self,
            text=self.APPLY_GLYPH,
            width=self.ACTION_BUTTON_WIDTH,
            height=26,
            font=ctk.CTkFont(size=18, weight="bold"),
            command=self._apply,
        )
        self.apply_button.place(relx=1.0, x=-10, y=10, anchor="ne")
        self.cancel_button = ctk.CTkButton(
            self,
            text=self.CANCEL_GLYPH,
            width=self.ACTION_BUTTON_WIDTH,
            height=26,
            font=ctk.CTkFont(size=18, weight="bold"),
            fg_color="#374151",
            command=self._cancel,
        )
        self.cancel_button.place(relx=1.0, x=-50, y=10, anchor="ne")
        self._action_tooltip = _HoverTooltip(
            self.apply_button,
            "Apply layout",
        )
        self._cancel_tooltip = _HoverTooltip(
            self.cancel_button,
            "Cancel changes",
        )
        self._render()

    @property
    def action_mode(self):
        return self._action_mode

    def set_action_mode(self, mode):
        if mode not in {"apply", "reset"}:
            raise ValueError("topology action mode is invalid")
        self._action_mode = mode
        tooltip = getattr(self, "_action_tooltip", None)
        if tooltip is not None:
            tooltip.set_text(
                "Apply layout" if mode == "apply" else "Reset layout"
            )
        return True

    def add_client(self, group):
        added = self.state.add_client(group)
        self._render()
        return added

    def remove_clients_from_draft(self):
        self.state.remove_clients_from_draft()
        self._render()

    def remove_client(self, machine_id):
        removed = self.state.remove_client(machine_id)
        self._render()
        return removed

    def set_client_color(self, machine_id, color):
        changed = self.state.set_client_color(machine_id, color)
        self._render()
        return changed

    def refresh_machine(self, group):
        refreshed = self.state.refresh_machine(group)
        self._render()
        return refreshed

    def cancel_edits(self):
        self._cancel()

    def _grid_origin(self):
        geometry = self._canvas_geometry()
        return (
            geometry.x_boundaries[geometry.origin_column],
            geometry.y_boundaries[geometry.origin_row],
        )

    def _canvas_geometry(self):
        width = int(self.canvas.winfo_width())
        height = int(self.canvas.winfo_height())
        if width <= 1:
            width = self.GRID_WIDTH
        if height <= 1:
            height = self.GRID_HEIGHT
        return TopologyGridGeometry(width, height)

    def _on_canvas_configure(self, _event):
        self._render()

    def _render(self):
        self.canvas.delete("all")
        self._cell_photos = {}
        geometry = self._canvas_geometry()
        for x in geometry.x_boundaries:
            self.canvas.create_line(x, 0, x, geometry.height, fill="#243041")
        for y in geometry.y_boundaries:
            self.canvas.create_line(0, y, geometry.width, y, fill="#243041")
        for cell in self.state.cell_views():
            left, top, right, bottom = geometry.cell_bounds(cell.x, cell.y)
            tag = f"machine:{cell.machine_id}"
            outline = INVALID_COLOR if cell.invalid else "#D7DEE8"
            width = 3 if cell.invalid else 1
            if cell.machine_id == self._keyboard_client:
                outline, width = "#8ad9ff", 3
            cell_w = max(1, right - left - 1)
            cell_h = max(1, bottom - top - 1)
            cx = (left + right) / 2
            cy = (top + bottom) / 2
            photo = None
            try:
                pil_img = _render_cell_image(
                    cell_w, cell_h, cell.color, outline, width, radius=6
                )
                photo = ImageTk.PhotoImage(pil_img)
            except Exception:
                photo = None

            if photo is not None:
                self._cell_photos[cell.machine_id] = photo
                rectangle = self.canvas.create_image(
                    left + 1,
                    top + 1,
                    anchor="nw",
                    image=photo,
                    tags=(tag, "machine-cell"),
                )
            else:
                rectangle = self.canvas.create_polygon(
                    *rounded_rectangle_points(left + 1, top + 1, right, bottom, radius=6),
                    smooth=False,
                    fill=cell.color,
                    outline=outline,
                    width=width,
                    tags=(tag, "machine-cell"),
                )
            label = self.canvas.create_text(
                cx,
                cy,
                text=cell.letter,
                fill="white",
                font=("Segoe UI", 13, "bold"),
                tags=(tag, "machine-cell"),
            )
            if cell.movable:
                for item in (rectangle, label):
                    self.canvas.tag_bind(
                        item,
                        "<ButtonPress-1>",
                        lambda event, machine_id=cell.machine_id: self._drag_start(
                            event,
                            machine_id,
                        ),
                    )
        if hasattr(self, "apply_button"):
            self.apply_button.lift()
        if hasattr(self, "cancel_button"):
            self.cancel_button.lift()

    def keyboard_clients(self):
        return [
            m for m in self.state.draft.machines
            if m.group.machine_id != self.state.draft.server_id
        ]

    def _keyboard_clear(self, event):
        self._keyboard_client = None
        self._render()

    def _keyboard_select(self, event):
        clients = self.keyboard_clients()
        if not clients:
            return
        index = next(
            (i for i, m in enumerate(clients) if m.group.machine_id == self._keyboard_client),
            0,
        )
        key = event.keysym
        if key in ('Return', 'space'):
            index = (index + 1) % len(clients)
        current = clients[index]
        current_id = current.group.machine_id
        self._keyboard_client = current_id
        moves = {'Left': (-1, 0), 'Right': (1, 0), 'Up': (0, -1), 'Down': (0, 1)}
        if key in moves:
            dx, dy = moves[key]
            grid = self._canvas_geometry()
            x, y = current.x + dx, current.y + dy
            if (0 <= x + grid.origin_column < grid.columns and
                    0 <= y + grid.origin_row < grid.rows):
                self.state.move_machine(current_id, x, y)
        self._render()
        return 'break'

    def _drag_start(self, event, machine_id):
        placed = next(
            machine
            for machine in self.state.draft.machines
            if machine.group.machine_id == machine_id
        )
        grid_x, grid_y = self._event_grid(event)
        self._drag = (machine_id, placed.x - grid_x, placed.y - grid_y)

    def _drag_motion(self, event):
        if self._drag is None:
            return
        machine_id, offset_x, offset_y = self._drag
        grid_x, grid_y = self._event_grid(event)
        self.state.move_machine(
            machine_id,
            x=grid_x + offset_x,
            y=grid_y + offset_y,
        )
        self._render()

    def _drag_end(self, event):
        self._drag_motion(event)
        self._drag = None

    def _event_grid(self, event):
        return self._canvas_geometry().event_grid(event.x, event.y)

    def _apply(self):
        tooltip = getattr(self, "_action_tooltip", None)
        if tooltip is not None:
            tooltip._hide()
        if self.on_rescan is not None and self.on_rescan() is False:
            return
        self.apply_current_draft()

    def apply_current_draft(self):
        result = self.state.draft.validate()
        if not result.is_valid:
            result = self.state.apply()
            self._render()
            if self.on_apply is not None:
                self.on_apply(result, self.state.active)
            return
        candidate = result.validated.activate(self.state.active.version + 1)
        accepted = True
        if self.on_apply is not None:
            accepted = self.on_apply(result, candidate) is not False
        if accepted:
            self.state.commit(candidate)
            self.set_action_mode("reset")
        self._render()

    def _cancel(self):
        tooltip = getattr(self, "_cancel_tooltip", None)
        if tooltip is not None:
            tooltip._hide()
        self.state.cancel()
        self._render()
        if self.on_cancel is not None:
            self.on_cancel()
