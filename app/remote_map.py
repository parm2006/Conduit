"""Pure map rendering shared with the monitor editor's squircle geometry."""
import math
import re
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFont

SQUIRCLE_EXPONENT = 3.888
MAP_OPACITY = 179  # 70% of 255 (+10% opacity); includes border and grid.
LAYOUT_FLASH_DURATION_MS = 4000
LAYOUT_FLASH_CAPTION = "Ctrl+Shift+Alt+B to adjust"
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def squircle_points(left, top, right, bottom, samples=96):
    cx, cy = (left + right) / 2, (top + bottom) / 2
    rx, ry = (right - left) / 2, (bottom - top) / 2
    points = []
    for index in range(samples):
        angle = 2 * math.pi * index / samples
        cosine, sine = math.cos(angle), math.sin(angle)
        points.extend((cx + rx * math.copysign(abs(cosine)**(2 / SQUIRCLE_EXPONENT), cosine),
                       cy + ry * math.copysign(abs(sine)**(2 / SQUIRCLE_EXPONENT), sine)))
    return points


def map_bounds(primary):
    left, top, right, _bottom = primary
    side = max(1, round((right - left) * 0.1))
    return left, top, side, side


def cursor_near_map(cursor, bounds):
    x, y, width, height = bounds
    cx, cy = x + width / 2, y + height / 2
    return (abs(cursor[0] - cx) <= width * math.sqrt(3) / 2
            and abs(cursor[1] - cy) <= height * math.sqrt(3) / 2)


def render_map(cells, active, side):
    """Cells: (machine_id, display_id, grid_x, grid_y, color), no labels."""
    scale = 3
    size = max(1, int(side)) * scale
    result = Image.new('RGBA', (size, size))
    if not cells:
        return result.resize((side, side))
    min_x, min_y = min(c[2] for c in cells), min(c[3] for c in cells)
    max_x, max_y = max(c[2] for c in cells) + 1, max(c[3] for c in cells) + 1
    tile = size / (max(max_x - min_x, max_y - min_y) + 2 / 3)
    origin_x = (size - (max_x - min_x) * tile) / 2 - min_x * tile
    origin_y = (size - (max_y - min_y) * tile) / 2 - min_y * tile
    bounds = [(origin_x + c[2] * tile, origin_y + c[3] * tile,
               origin_x + (c[2] + 1) * tile, origin_y + (c[3] + 1) * tile) for c in cells]
    mask = Image.new('L', result.size)
    # Union of each occupied square plus its own 1/3-tile fade, preserving L shapes.
    for box in bounds:
        local = Image.new('L', result.size)
        draw = ImageDraw.Draw(local)
        for step in range(24, -1, -1):
            offset = tile / 3 * step / 24
            draw.rectangle((box[0] - offset, box[1] - offset,
                            box[2] + offset, box[3] + offset),
                           fill=round(255 * (1 - step / 24)))
        mask = ImageChops.lighter(mask, local)
    lines = Image.new('L', result.size)
    draw = ImageDraw.Draw(lines)
    for column in range(min_x, max_x + 1):
        x = round(origin_x + column * tile)
        draw.line((x, 0, x, size), fill=255, width=scale)
    for row in range(min_y, max_y + 1):
        y = round(origin_y + row * tile)
        draw.line((0, y, size, y), fill=255, width=scale)
    result.paste((255, 255, 255, 255), (0, 0, size, size), ImageChops.multiply(lines, mask))
    draw = ImageDraw.Draw(result)
    order = sorted(range(len(cells)), key=lambda i: cells[i][:2] == active)
    for index in order:
        cell, box = cells[index], bounds[index]
        selected = cell[:2] == active
        color = ImageColor.getrgb(cell[4])
        inset = -tile * .075 if selected else scale * .7
        points = squircle_points(box[0] + inset, box[1] + inset,
                                 box[2] - inset, box[3] - inset)
        draw.polygon(points, fill=(*color, 255))
        if selected:
            draw.line(points + points[:2], fill=(255, 255, 255, 255), width=3 * scale, joint='curve')
    result = result.resize((side, side), Image.Resampling.LANCZOS)
    result.putalpha(result.getchannel('A').point(lambda alpha: round(alpha * (MAP_OPACITY / 255.0))))
    return result


def layout_flash_position(primary, image_size):
    """Position the layout flash in the top-left corner of the primary display, matching Remote Mode."""
    del image_size
    left, top, _right, _bottom = primary
    return int(left + 12), int(top + 12)


def render_layout_flash(cells, active, side, caption=LAYOUT_FLASH_CAPTION):
    """Render the squircle monitor map with an optional pill caption below it."""
    side = max(1, int(side))
    map_img = render_map(cells, active, side)
    if not caption:
        return map_img
    try:
        font = ImageFont.truetype("segoeui.ttf", 13)
    except OSError:
        font = ImageFont.load_default()
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    bbox = probe.textbbox((0, 0), caption, font=font)
    text_w = max(1, bbox[2] - bbox[0])
    text_h = max(1, bbox[3] - bbox[1])
    pill_w = text_w + 24
    pill_h = 28
    gap = 6
    canvas_w = max(side, pill_w)
    canvas_h = side + gap + pill_h
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    canvas.paste(map_img, ((canvas_w - side) // 2, 0), map_img)
    draw = ImageDraw.Draw(canvas)
    pill_left = (canvas_w - pill_w) // 2
    pill_top = side + gap
    draw.rounded_rectangle(
        (pill_left, pill_top, pill_left + pill_w, pill_top + pill_h),
        radius=14,
        fill=(17, 24, 39, 210),
        outline=(255, 255, 255, 55),
        width=1,
    )
    text_x = pill_left + (pill_w - text_w) // 2 - bbox[0]
    text_y = pill_top + (pill_h - text_h) // 2 - bbox[1]
    draw.text((text_x, text_y), caption, font=font, fill=(243, 244, 246, 245))
    return canvas


def serialize_layout_flash_cells(topology, session_colors):
    """Serialize topology cells into JSON-safe dicts for Peer layout flashes."""
    from app.topology_editor import CLIENT_COLORS, SERVER_COLOR

    cells = []
    if topology is None:
        return cells
    colors = session_colors if isinstance(session_colors, dict) else {}
    for placed in topology.machines:
        machine_id = placed.group.machine_id
        color = SERVER_COLOR if machine_id == topology.server_id else colors.get(machine_id, CLIENT_COLORS[0])
        for cell in placed.group.cells:
            cells.append({
                "machine_id": machine_id,
                "display_id": cell.display_id,
                "x": int(placed.x + cell.x),
                "y": int(placed.y + cell.y),
                "color": color,
            })
    return cells


def parse_layout_flash_cells(raw_cells):
    """Validate and convert serialized layout-flash cells into render_map tuples."""
    if not isinstance(raw_cells, list) or not (1 <= len(raw_cells) <= 32):
        return []
    parsed = []
    for item in raw_cells:
        if not isinstance(item, dict):
            return []
        machine_id = item.get("machine_id")
        display_id = item.get("display_id")
        x = item.get("x")
        y = item.get("y")
        color = item.get("color")
        if (
            not isinstance(machine_id, str) or not machine_id.strip()
            or not isinstance(display_id, str) or not display_id.strip()
            or isinstance(x, bool) or type(x) is not int or not (-100 <= x <= 100)
            or isinstance(y, bool) or type(y) is not int or not (-100 <= y <= 100)
            or not isinstance(color, str) or not _HEX_COLOR_RE.fullmatch(color)
        ):
            return []
        parsed.append((machine_id.strip(), display_id.strip(), x, y, color))
    return parsed


def render_cursor_spinner_frame(angle_deg: float, size: int = 44) -> Image.Image:
    """Render one frame of a purple circular loading wheel for around the cursor."""
    side = max(16, int(size))
    scale = 2
    canvas_size = side * scale
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = 4 * scale
    box = (pad, pad, canvas_size - pad, canvas_size - pad)
    stroke = max(2, 4 * scale)
    # Subtle dark translucent track
    draw.arc(box, start=0, end=360, fill=(24, 24, 34, 130), width=stroke)
    # Bright purple rotating arc
    start = float(angle_deg) % 360.0
    draw.arc(box, start=start, end=start + 115.0, fill=(168, 85, 247, 245), width=stroke)
    return img.resize((side, side), Image.Resampling.LANCZOS)
