"""Shared Windows 11 Fluent Design tokens and reusable controls for Freefall.

Visual layer only — contains no agent, shortcut, or task-execution logic.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from dataclasses import dataclass


@dataclass(frozen=True)
class FluentTokens:
    font_family: str = "Segoe UI Variable Text"

    # Text
    text_primary: str = "#1B1B1B"
    text_secondary: str = "#616161"
    text_placeholder: str = "#8A8A8A"

    # Accent
    accent: str = "#0067C0"
    accent_hover: str = "#005DA6"
    accent_pressed: str = "#004E8C"
    accent_tint_bg: str = "#E5F1FB"
    accent_tint_border: str = "#99C7EC"
    accent_tint_text: str = "#004E8C"
    chevron_lower: str = "#66A4D9"  # 60% white over #0067C0

    # Status
    success: str = "#0F7B0F"
    danger: str = "#C42B1C"
    busy: str = "#CA5010"

    # Surfaces
    window_bg: str = "#F3F3F3"
    bar_bg: str = "#F9F9F9"
    card_bg: str = "#FFFFFF"

    # Borders
    border_window: str = "#D6D6D6"
    border_card: str = "#E5E5E5"
    divider_row: str = "#EDEDED"
    border_control: str = "#D0D0D0"
    border_control_bottom: str = "#BDBDBD"
    border_field: str = "#C8C8C8"
    border_field_bottom: str = "#8A8A8A"
    mode_divider: str = "#E3E3E3"

    # Control states
    secondary_bg: str = "#FBFBFB"
    secondary_hover: str = "#F3F3F3"
    disabled_bg: str = "#F0F0F0"
    disabled_border: str = "#E0E0E0"
    disabled_fg: str = "#A6A6A6"
    ghost_hover: str = "#EBEBEB"  # ~rgba(0,0,0,0.06) on #F9F9F9 / #F3F3F3

    # Fluent toggle switch
    toggle_off_border: str = "#8A8A8A"
    toggle_off_knob: str = "#5D5D5D"

    # InfoBar
    infobar_bg: str = "#FFF4CE"
    infobar_border: str = "#F0DFA8"
    infobar_icon: str = "#7A5C00"

    # Radii (px)
    radius_window: int = 8
    radius_card: int = 8
    radius_control: int = 4
    radius_mode_group: int = 6
    radius_app_icon: int = 5


TOKENS = FluentTokens()


def draw_rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    **kwargs,
) -> int:
    """Draw a smooth rounded rectangle on a Tkinter Canvas."""
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    if r <= 0.5:
        return canvas.create_rectangle(x1, y1, x2, y2, **kwargs)
    pts = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=20, **kwargs)


def draw_app_icon(
    canvas: tk.Canvas,
    x: float,
    y: float,
    size: int,
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw the accent rounded-square app icon with stacked downward chevrons."""
    draw_rounded_rect(
        canvas, x, y, x + size, y + size, t.radius_app_icon,
        fill=t.accent, outline="", tags=tags,
    )
    cx = x + size / 2.0
    dx = size * 0.24
    dy = size * 0.14
    w = max(1.6, size * 0.095)
    # Upper chevron (100% white)
    y1 = y + size * 0.34
    canvas.create_line(
        cx - dx, y1, cx, y1 + dy, cx + dx, y1,
        fill="#FFFFFF", width=w, capstyle="round", joinstyle="round", tags=tags,
    )
    # Lower chevron (60% white over #0067C0)
    y2 = y + size * 0.55
    canvas.create_line(
        cx - dx, y2, cx, y2 + dy, cx + dx, y2,
        fill=t.chevron_lower, width=w, capstyle="round", joinstyle="round", tags=tags,
    )


def draw_primary_button(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    text: str,
    state: str = "normal",
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw a Windows 11 Fluent primary button (normal | hover | pressed | disabled)."""
    if state == "disabled":
        bg, border, fg = t.disabled_bg, t.disabled_border, t.disabled_fg
    elif state == "pressed":
        bg, border, fg = t.accent_pressed, t.accent_pressed, "#FFFFFF"
    elif state == "hover":
        bg, border, fg = t.accent_hover, t.accent_hover, "#FFFFFF"
    else:
        bg, border, fg = t.accent, t.accent_hover, "#FFFFFF"
    draw_rounded_rect(canvas, x1, y1, x2, y2, t.radius_control, fill=bg, outline=border, width=1, tags=tags)
    canvas.create_text(
        (x1 + x2) / 2.0, (y1 + y2) / 2.0,
        text=text, fill=fg, font=(t.font_family, 10, "bold"), tags=tags,
    )


def draw_secondary_button(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    text: str,
    state: str = "normal",
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw a Windows 11 Fluent secondary button (normal | hover | pressed)."""
    bg = t.secondary_hover if state in ("hover", "pressed") else t.secondary_bg
    draw_rounded_rect(
        canvas, x1, y1, x2, y2, t.radius_control,
        fill=bg, outline=t.border_control, width=1, tags=tags,
    )
    canvas.create_line(x1 + 3, y2, x2 - 3, y2, fill=t.border_control_bottom, width=1, tags=tags)
    canvas.create_text(
        (x1 + x2) / 2.0, (y1 + y2) / 2.0,
        text=text, fill=t.text_primary, font=(t.font_family, 10), tags=tags,
    )


def draw_small_toggle(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    text: str,
    active: bool,
    hovered: bool = False,
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw a compact Windows 11 toggle button (Fastest / Safe)."""
    if active:
        bg = t.accent_tint_bg
        border = t.accent_tint_border
        fg = t.accent_tint_text
        weight = "bold"
    else:
        bg = t.secondary_hover if hovered else t.card_bg
        border = t.border_control
        fg = t.text_primary
        weight = "normal"
    draw_rounded_rect(canvas, x1, y1, x2, y2, t.radius_control, fill=bg, outline=border, width=1, tags=tags)
    canvas.create_text(
        (x1 + x2) / 2.0, (y1 + y2) / 2.0,
        text=text, fill=fg, font=(t.font_family, 9, weight), tags=tags,
    )


def draw_ghost_icon(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    glyph: str,
    hovered: bool = False,
    is_close: bool = False,
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw a transparent ghost icon button (settings, minimize, close)."""
    if hovered:
        bg = t.danger if is_close else t.ghost_hover
        fg = "#FFFFFF" if is_close else t.text_primary
        draw_rounded_rect(canvas, x1, y1, x2, y2, t.radius_control, fill=bg, outline="", tags=tags)
    else:
        fg = t.text_secondary
    canvas.create_text(
        (x1 + x2) / 2.0, (y1 + y2) / 2.0,
        text=glyph, fill=fg, font=(t.font_family, 11 if glyph != "×" else 12), tags=tags,
    )


def draw_text_field(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    focused: bool = False,
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw a Windows 11 text field container with bottom accent focus underline."""
    draw_rounded_rect(
        canvas, x1, y1, x2, y2, t.radius_control,
        fill=t.card_bg, outline=t.border_field, width=1, tags=tags,
    )
    if focused:
        canvas.create_line(x1 + 2, y2 - 1, x2 - 2, y2 - 1, fill=t.accent, width=2, tags=tags)
    else:
        canvas.create_line(x1 + 2, y2, x2 - 2, y2, fill=t.border_field_bottom, width=1, tags=tags)


def draw_fluent_toggle(
    canvas: tk.Canvas,
    x: float,
    y: float,
    is_on: bool,
    hovered: bool = False,
    t: FluentTokens = TOKENS,
    tags: str = "",
) -> None:
    """Draw a 40x20 Fluent toggle switch pill with 12px (14px hover) circular knob."""
    w, h = 40, 20
    if is_on:
        bg, border, knob = t.accent, t.accent, "#FFFFFF"
    else:
        bg, border, knob = t.card_bg, t.toggle_off_border, t.toggle_off_knob
    draw_rounded_rect(canvas, x, y, x + w, y + h, 10, fill=bg, outline=border, width=1, tags=tags)
    kr = 7.0 if hovered else 6.0
    kx = (x + w - 10) if is_on else (x + 10)
    ky = y + h / 2.0
    canvas.create_oval(kx - kr, ky - kr, kx + kr, ky + kr, fill=knob, outline="", tags=tags)


def apply_windows_rounded_corners(widget: tk.Tk | tk.Toplevel) -> None:
    """Apply Windows 11 DWM rounded corners (8px) and native window shadow."""
    if sys.platform != "win32":
        return
    try:
        widget.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        pref = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass
