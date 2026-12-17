"""OpenAI Sky-inspired glass theme tokens, Windows Acrylic blur, and easing helpers.

Visual layer only — contains no agent, shortcut, or task-execution logic.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from dataclasses import dataclass


@dataclass(frozen=True)
class GlassTheme:
    name: str
    acrylic_abgr: int  # 0xAABBGGRR for Windows SetWindowCompositionAttribute
    transparent_key: str
    panel_bg: str      # Fallback if Acrylic unavailable
    panel_border: str
    text: str
    text_muted: str
    text_placeholder: str
    icon_muted: str
    icon_hover_bg: str
    track_bg: str
    thumb_bg: str
    thumb_shadow: str
    thumb_text: str
    field_bg: str
    field_border: str
    field_inset: str
    run_bg: str
    run_fg: str
    run_dim_bg: str
    run_dim_fg: str
    chip_bg: str
    chip_border_bottom: str
    pill_bg: str
    pill_fg: str
    pill_active_bg: str
    pill_active_fg: str
    dot_ready: str
    dot_ready_ring: str
    dot_busy: str
    dot_busy_ring: str
    dot_mic: str
    dot_mic_ring: str
    dot_err: str
    reply_bg: str


# Transparent color key used so Tkinter Canvas lets Windows Acrylic blur show through.
ACRYLIC_KEY = "#010203"

LIGHT_THEME = GlassTheme(
    name="light",
    acrylic_abgr=0x18FCFAFA,  # ~10% tint + Windows 11 Acrylic's built-in frosted white luminosity
    transparent_key="#fafafc",
    panel_bg="#f6f6f9",       # fallback if Acrylic unavailable
    panel_border="#ffffff",
    text="#17171c",
    text_muted="#7e7e86",
    text_placeholder="#9999a1",
    icon_muted="#76767e",
    icon_hover_bg="#e6e6eb",
    track_bg="#e7e7ec",
    thumb_bg="#ffffff",
    thumb_shadow="#d5d5dc",
    thumb_text="#17171c",
    field_bg="#fafafc",
    field_border="#e3e3e8",
    field_inset="#ededf2",
    run_bg="#17171c",
    run_fg="#ffffff",
    run_dim_bg="#b0b0b6",
    run_dim_fg="#f7f7fa",
    chip_bg="#e6e6eb",
    chip_border_bottom="#cfcfd6",
    pill_bg="#e7e7ec",
    pill_fg="#5a5a62",
    pill_active_bg="#d2e4fa",
    pill_active_fg="#0a6cff",
    dot_ready="#30d158",
    dot_ready_ring="#c7eed3",
    dot_busy="#ff9f0a",
    dot_busy_ring="#f6dec0",
    dot_mic="#ff453a",
    dot_mic_ring="#f7ccc9",
    dot_err="#ff453a",
    reply_bg="#f0f0f5",
)

DARK_THEME = GlassTheme(
    name="dark",
    acrylic_abgr=0x28221C1C,  # ~16% dark tint + Windows 11 Acrylic frost
    transparent_key="#1c1c22",
    panel_bg="#232329",       # fallback if Acrylic unavailable
    panel_border="#484852",
    text="#f3f3f6",
    text_muted="#9999a3",
    text_placeholder="#767680",
    icon_muted="#9a9aa4",
    icon_hover_bg="#393942",
    track_bg="#33333b",
    thumb_bg="#ebebef",
    thumb_shadow="#16161b",
    thumb_text="#17171c",
    field_bg="#2e2e36",
    field_border="#3f3f49",
    field_inset="#26262d",
    run_bg="#f5f5f7",
    run_fg="#17171c",
    run_dim_bg="#64646d",
    run_dim_fg="#232329",
    chip_bg="#3c3c46",
    chip_border_bottom="#25252c",
    pill_bg="#383842",
    pill_fg="#b8b8c2",
    pill_active_bg="#254266",
    pill_active_fg="#64b5ff",
    dot_ready="#30d158",
    dot_ready_ring="#225233",
    dot_busy="#ff9f0a",
    dot_busy_ring="#593f1b",
    dot_mic="#ff453a",
    dot_mic_ring="#5c2424",
    dot_err="#ff453a",
    reply_bg="#2b2b33",
)


def get_theme(name: str) -> GlassTheme:
    return DARK_THEME if str(name).lower() == "dark" else LIGHT_THEME


def cubic_bezier(t: float, x1: float = 0.32, y1: float = 0.72, x2: float = 0.24, y2: float = 1.0) -> float:
    """Evaluate a 1D CSS cubic-bezier(x1, y1, x2, y2) easing curve for t in [0, 1]."""
    t = max(0.0, min(1.0, t))
    if t in (0.0, 1.0):
        return t
    # Newton-Raphson solve for parameter u where Bx(u) == t
    u = t
    for _ in range(6):
        inv = 1.0 - u
        bx = 3 * inv * inv * u * x1 + 3 * inv * u * u * x2 + u * u * u
        dbx = 3 * inv * inv * x1 + 6 * inv * u * (x2 - x1) + 3 * u * u * (1.0 - x2)
        if abs(dbx) < 1e-6:
            break
        u = max(0.0, min(1.0, u - (bx - t) / dbx))
    inv = 1.0 - u
    return 3 * inv * inv * u * y1 + 3 * inv * u * u * y2 + u * u * u


def lerp_color(hex_a: str, hex_b: str, t: float) -> str:
    """Linearly interpolate between two #RRGGBB hex colors."""
    t = max(0.0, min(1.0, t))
    ra, ga, ba = int(hex_a[1:3], 16), int(hex_a[3:5], 16), int(hex_a[5:7], 16)
    rb, gb, bb = int(hex_b[1:3], 16), int(hex_b[3:5], 16), int(hex_b[5:7], 16)
    r = int(round(ra + (rb - ra) * t))
    g = int(round(ga + (gb - ga) * t))
    b = int(round(ba + (bb - ba) * t))
    return f"#{r:02x}{g:02x}{b:02x}"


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
    return canvas.create_polygon(pts, smooth=True, splinesteps=24, **kwargs)


class _ACCENT_POLICY(ctypes.Structure):
    _fields_ = [
        ("AccentState", ctypes.c_int),
        ("AccentFlags", ctypes.c_int),
        ("GradientColor", ctypes.c_uint32),
        ("AnimationId", ctypes.c_int),
    ]


class _WINCOMPATTRDATA(ctypes.Structure):
    _fields_ = [
        ("Attribute", ctypes.c_int),
        ("Data", ctypes.POINTER(_ACCENT_POLICY)),
        ("SizeOfData", ctypes.c_size_t),
    ]


def apply_windows_glass(widget: tk.Tk | tk.Toplevel, theme: GlassTheme) -> bool:
    """Apply Windows 11 native rounded corners + drop shadow.

    Returns False for native Acrylic blur in Tkinter because Win32
    SetWindowCompositionAttribute conflicts with Tkinter GDI colorkeying;
    the caller falls back to a semi-opaque alpha panel with DWM rounded corners.
    """
    if sys.platform != "win32":
        return False
    try:
        widget.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()
        # Windows 11 rounded corners (DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2)
        pref = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass
    return False
