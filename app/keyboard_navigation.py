"""Keyboard traversal for live CustomTkinter controls, scoped to one window."""
import tkinter as tk

import customtkinter as ctk


_FIELDS = (ctk.CTkEntry, ctk.CTkComboBox)
_TOGGLES = (ctk.CTkSwitch, ctk.CTkCheckBox, ctk.CTkRadioButton)
_CONTROLS = _FIELDS + _TOGGLES + (ctk.CTkButton, ctk.CTkOptionMenu)


def _control(widget):
    while widget is not None and not isinstance(widget, (tk.Tk, tk.Toplevel)):
        if isinstance(widget, _CONTROLS) or getattr(widget, 'keyboard_layout', False):
            return widget
        widget = widget.master
    return None


def _enabled(widget):
    if getattr(widget, 'keyboard_layout', False):
        return bool(widget.master.keyboard_clients())
    return widget.cget('state') != 'disabled'


def _visible_controls(parent):
    for widget in parent.winfo_children():
        if isinstance(widget, (tk.Toplevel, tk.Menu)) or not widget.winfo_ismapped():
            continue
        if isinstance(widget, _CONTROLS) or getattr(widget, 'keyboard_layout', False):
            if _enabled(widget):
                yield widget
        elif isinstance(widget, ctk.CTkTabview):
            yield from _visible_controls(widget._segmented_button)
            yield from _visible_controls(widget.tab(widget.get()))
            for child in widget.winfo_children():
                if child is not widget._segmented_button and child not in widget._tab_dict.values():
                    if child.winfo_ismapped():
                        yield from _visible_controls(child)
        else:
            yield from _visible_controls(widget)


def _reveal(widget):
    parent = widget.master
    while parent is not None:
        if isinstance(parent, ctk.CTkScrollableFrame):
            canvas = parent._parent_canvas
            top = widget.winfo_rooty() - canvas.winfo_rooty()
            bottom = top + widget.winfo_height() - canvas.winfo_height()
            if top < 0 or bottom > 0:
                delta = top if top < 0 else bottom
                canvas.yview_moveto(canvas.yview()[0] + delta / max(1, parent.winfo_height()))
            break
        parent = parent.master


def _visual_order(widgets):
    """Order controls top-to-bottom, grouping same-row widgets left-to-right."""
    ordered = sorted(widgets, key=lambda w: (w.winfo_rooty() + w.winfo_height() // 2, w.winfo_rootx()))
    rows = []
    for widget in ordered:
        cy = widget.winfo_rooty() + widget.winfo_height() // 2
        if rows and abs(cy - rows[-1][0]) <= 14:
            rows[-1][1].append(widget)
        else:
            rows.append((cy, [widget]))
    result = []
    for _cy, row in rows:
        row.sort(key=lambda w: (w.winfo_rootx(), w.winfo_rooty()))
        result.extend(row)
    return result


def install_keyboard_navigation(window):
    if not isinstance(window, (tk.Tk, tk.Toplevel)) or getattr(window, '_keyboard_installed', False):
        return
    window._keyboard_installed = True
    # On Windows Tk, 0x08 is NumLock (Mod1) while Alt is 0x20000.
    is_win32 = window.tk.call('tk', 'windowingsystem') == 'win32'
    ctrl_alt_mask = (0x0004 | 0x20000) if is_win32 else (0x0004 | 0x0008)
    ring = []

    def clear(event):
        while ring:
            ring.pop().destroy()

    def highlight(event):
        control = _control(event.widget)
        if control is None:
            return
        clear(event)
        for position in (dict(relwidth=1, height=2), dict(relwidth=1, height=2, rely=1, y=-2),
                         dict(relheight=1, width=2), dict(relheight=1, width=2, relx=1, x=-2)):
            edge = tk.Frame(control, bg='#8ad9ff', takefocus=False)
            edge.place(**position)
            ring.append(edge)

    def traverse(event):
        if event.state & ctrl_alt_mask:  # Preserve Control and Alt shortcuts.
            return
        controls = _visual_order(_visible_controls(window))
        if not controls:
            return
        current = _control(event.widget)
        step = -1 if event.state & 1 or event.keysym == 'ISO_Left_Tab' else 1
        index = controls.index(current) + step if current in controls else (0 if step > 0 else -1)
        target = controls[index % len(controls)]
        _reveal(target)
        if isinstance(target, _FIELDS):
            target._entry.focus_set()
        elif isinstance(target, _CONTROLS):
            target._canvas.focus_set()
        else:
            target.focus_set()
        return 'break'

    def activate(event):
        control = _control(event.widget)
        if control is None or not _enabled(control) or event.state & ctrl_alt_mask:
            return
        if isinstance(control, _FIELDS):
            if isinstance(control, ctk.CTkComboBox) and event.keysym in ('Down', 'F4'):
                control._open_dropdown_menu()
                return 'break'
            return  # Entries retain text input, including spaces and their own Return binding.
        if event.keysym in ('Down', 'F4') and not isinstance(control, ctk.CTkOptionMenu):
            return
        if isinstance(control, ctk.CTkOptionMenu):
            control._open_dropdown_menu()
        elif isinstance(control, _TOGGLES):
            (control.invoke if isinstance(control, ctk.CTkRadioButton) else control.toggle)()
        elif isinstance(control, ctk.CTkButton):
            control.invoke()
        else:
            return
        return 'break'

    window.bind('<FocusIn>', highlight, add='+')
    window.bind('<FocusOut>', clear, add='+')
    window.bind('<Tab>', traverse, add='+')
    window.bind('<Shift-Tab>', traverse, add='+')
    window.bind('<ISO_Left_Tab>', traverse, add='+')
    for key in ('Return', 'KP_Enter', 'space', 'Down', 'F4'):
        window.bind(f'<{key}>', activate, add='+')
