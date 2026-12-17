"""Skydive-style floating HUD, voice listener, and capture-excluded overlay for Freefall on Windows.

Runs with `.venv\\Scripts\\pythonw.exe` (no console window) and drives
`freefall.exe` with capture-excluded UI, animated AI cursor, arrows/boxes,
interactive safety confirmations, mid-task steering, and Windows speech input.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox
from typing import Optional

from freefall.hud_theme import (
    GlassTheme,
    apply_windows_glass,
    cubic_bezier,
    draw_rounded_rect,
    get_theme,
    lerp_color,
)
from freefall.win_apps import (
    clear_stale_tasks,
    format_open_windows_hint,
    list_open_windows,
    prepare_multitask_context,
    reset_freefall_memory,
    select_models_for_task,
    try_fast_open,
)

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

REPO_DIR = Path(__file__).resolve().parent
FREEFALL_EXE = REPO_DIR / ".venv" / "Scripts" / "freefall.exe"
RUNS_DIR = REPO_DIR / "runs"
SETTINGS_PATH = Path.home() / ".freefall" / "hud_settings.json"
DEFAULT_PROVIDER = os.environ.get(
    "FREEFALL_PROVIDER", "openrouter:google/gemini-3.1-flash-lite"
)
DEFAULT_DECIDER = os.environ.get("FREEFALL_DECIDER", "local")

# Visual theme
BG = "#111318"
BG_INPUT = "#1a1e26"
BG_PILL = "#1d222c"
BORDER = "#2c3340"
FG = "#f1f5f9"
FG_MUTED = "#94a3b8"
ACCENT = "#3b82f6"
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#ef4444"
CYAN = "#22d3ee"
TRANSPARENT_KEY = "#010203"

# Win32 window flags
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WDA_EXCLUDEFROMCAPTURE = 0x00000011

# Streaming parser regexes
CMD_RE = re.compile(r"^\[\s*[\d.]+\]\s+cmd\s+\S+\s+(.+)$")
SAY_RE = re.compile(r'^\[\s*[\d.]+\]\s+say:\s+"?(.*?)"?$')
RESULT_RE = re.compile(r"^\[\s*[\d.]+\]\s+result:\s+(.+)$")
CONFIRM_RE = re.compile(r"\[confirm\]\s*(.+?)\s*Run it\?\s*\[y/N\]", re.IGNORECASE)
BOX_RE = re.compile(
    r'^(?:box|highlight)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)(?:\s+"([^"]*)")?$'
)
ARROW_RE = re.compile(r"^arrow\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)$")
POINT_CMD_RE = re.compile(r"^(?:click|double|move|point)\s+(-?\d+)\s+(-?\d+)")
CIRCLE_RE = re.compile(r"^circle\s+(-?\d+)\s+(-?\d+)\s+(-?\d+)")
ANSWER_CMD_RE = re.compile(r'^answer\s+"(.*)"$')
SAY_CMD_RE = re.compile(r'^say\s+"(.*)"$')
CAPTURE_RE = re.compile(r"(\d+)x(\d+),\s+\d+\s+KB")


def exclude_from_capture(widget: tk.Misc) -> None:
    """Hide a Tkinter window from screen capture while keeping it visible on screen."""
    if sys.platform != "win32":
        return
    try:
        widget.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def load_settings() -> dict:
    """Load HUD user settings from ~/.freefall/hud_settings.json."""
    defaults = {
        "permissions_granted": False,
        "default_browser": "chrome",
        "screen_access": True,
        "input_access": True,
        "mic_access": True,
        "speed_mode": "fastest",
        "action_speed": "fast",
        "safe_checks": False,
        "custom_instructions": "",
        "provider": "auto",
        "theme": "light",
        "tasks_count": 0,
    }
    try:
        if SETTINGS_PATH.exists():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
    except (OSError, ValueError):
        pass
    return defaults


def save_settings(settings: dict) -> None:
    """Persist HUD user settings cleanly without storing secrets."""
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    action_speed = str(settings.get("action_speed", "fast"))
    if action_speed not in {"deliberate", "balanced", "fast"}:
        action_speed = "fast"
    safe = {
        "permissions_granted": bool(settings.get("permissions_granted", False)),
        "default_browser": str(settings.get("default_browser", "chrome") or "chrome"),
        "screen_access": bool(settings.get("screen_access", True)),
        "input_access": bool(settings.get("input_access", True)),
        "mic_access": bool(settings.get("mic_access", True)),
        "speed_mode": "fastest" if settings.get("speed_mode") == "fastest" else "normal",
        "action_speed": action_speed,
        "safe_checks": bool(settings.get("safe_checks", False)),
        "custom_instructions": str(settings.get("custom_instructions", ""))[:400],
        "provider": str(settings.get("provider", "auto") or "auto"),
        "theme": "dark" if str(settings.get("theme", "light")).lower() == "dark" else "light",
        "tasks_count": int(settings.get("tasks_count", 0)),
    }
    SETTINGS_PATH.write_text(json.dumps(safe, indent=2), encoding="utf-8")


def save_env_key(name: str, api_key: str) -> None:
    """Save an API key to HKCU\\Environment and current process env."""
    clean = api_key.strip()
    if not clean:
        return
    os.environ[name] = clean
    if winreg is None:
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, clean)


def load_env_key(name: str) -> Optional[str]:
    """Load an API key from env or HKCU\\Environment (never logs value)."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            if isinstance(val, str) and val.strip():
                return val.strip()
    except OSError:
        return None
    return None


def save_openrouter_key(api_key: str) -> None:
    save_env_key("OPENROUTER_API_KEY", api_key)


def load_openrouter_key() -> Optional[str]:
    return load_env_key("OPENROUTER_API_KEY")


def load_openai_key() -> Optional[str]:
    return load_env_key("OPENAI_API_KEY")


def load_deepseek_key() -> Optional[str]:
    return load_env_key("DEEPSEEK_API_KEY")


def default_decider() -> str:
    """Use OpenRouter structured verification (no OpenAI 429 limit), else local heuristic."""
    if os.environ.get("FREEFALL_DECIDER", "").strip():
        return os.environ["FREEFALL_DECIDER"].strip()
    return f"structured:{DEFAULT_PROVIDER}" if load_openrouter_key() else "local"


def build_run_command(
    task_text: str,
    mode: str,
    speed_mode: str = "fastest",
    safe_checks: bool = False,
    provider: str = DEFAULT_PROVIDER,
    decider: Optional[str] = None,
    freefall_exe: Path = FREEFALL_EXE,
) -> list[str]:
    """Construct the `freefall run` command line for the selected mode and speed."""
    fps = "6" if speed_mode == "fastest" else "4"
    max_turns = "25" if mode == "live" else "8"
    chosen_decider = decider if decider is not None else default_decider()
    cmd = [
        str(freefall_exe),
        "run",
        "--provider", provider,
        "--decider", chosen_decider,
        "--fps", fps,
        "--max-turns", max_turns,
        "--text", task_text,
    ]
    if mode == "live":
        cmd.extend(["--live", "--yes-live"])
        if not safe_checks:
            cmd.append("--no-confirm")
    else:
        cmd.append("--dry-run")
    return cmd


def parse_stream_line(line: str) -> Optional[dict]:
    """Parse one stdout line or prompt from `freefall run` into a structured UI event."""
    text = line.strip()
    if not text:
        return None

    cm_prompt = CONFIRM_RE.search(text)
    if cm_prompt:
        return {"kind": "confirm", "prompt": cm_prompt.group(1).strip()}

    m = CAPTURE_RE.search(text)
    if m and "turn " in text:
        return {"kind": "frame", "frame_w": int(m.group(1)), "frame_h": int(m.group(2))}

    m = CMD_RE.match(text)
    if m:
        cmd = m.group(1).strip()
        event: dict = {"kind": "cmd", "cmd": cmd}
        if cmd == "clear":
            event["overlay"] = {"shape": "clear"}
            return event
        bm = BOX_RE.match(cmd)
        if bm:
            event["overlay"] = {
                "shape": "box",
                "x": int(bm.group(1)),
                "y": int(bm.group(2)),
                "w": int(bm.group(3)),
                "h": int(bm.group(4)),
                "label": bm.group(5) or "",
            }
            return event
        arm = ARROW_RE.match(cmd)
        if arm:
            event["overlay"] = {
                "shape": "arrow",
                "x1": int(arm.group(1)),
                "y1": int(arm.group(2)),
                "x2": int(arm.group(3)),
                "y2": int(arm.group(4)),
            }
            return event
        cm = CIRCLE_RE.match(cmd)
        if cm:
            event["overlay"] = {
                "shape": "circle",
                "x": int(cm.group(1)),
                "y": int(cm.group(2)),
                "r": int(cm.group(3)),
            }
            return event
        pm = POINT_CMD_RE.match(cmd)
        if pm:
            event["overlay"] = {"shape": "point", "x": int(pm.group(1)), "y": int(pm.group(2))}
            return event
        am = ANSWER_CMD_RE.match(cmd)
        if am:
            event["text"] = am.group(1)
            return event
        sm = SAY_CMD_RE.match(cmd)
        if sm:
            event["text"] = sm.group(1)
            return event
        return event

    m = SAY_RE.match(text)
    if m:
        return {"kind": "say", "text": m.group(1)}

    m = RESULT_RE.match(text)
    if m:
        return {"kind": "result", "text": m.group(1)}

    lower = text.lower()
    if (
        lower.startswith("aborted:")
        or lower.startswith("error:")
        or "traceback" in lower
        or "could not" in lower
        or "requires the esc" in lower
        or "providererror" in lower
        or "insufficient balance" in lower
        or "no credits remaining" in lower
        or "429 too many requests" in lower
        or "step_done returned no verdict" in lower
    ):
        return {"kind": "error", "text": text}

    return None


def scale_rect(
    x: int,
    y: int,
    w: int,
    h: int,
    frame_w: int,
    frame_h: int,
    screen_w: int,
    screen_h: int,
) -> tuple[int, int, int, int]:
    """Scale screenshot coordinates to physical screen coordinates."""
    sx = screen_w / max(frame_w, 1)
    sy = screen_h / max(frame_h, 1)
    return (
        int(round(x * sx)),
        int(round(y * sy)),
        int(round((x + w) * sx)),
        int(round((y + h) * sy)),
    )


def scale_point(
    x: int,
    y: int,
    frame_w: int,
    frame_h: int,
    screen_w: int,
    screen_h: int,
    normalized_grid: bool = False,
) -> tuple[int, int]:
    """Scale a frame-pixel coordinate (default) or 0-1000 grid coordinate to screen pixels."""
    if normalized_grid and 0 <= x <= 1000 and 0 <= y <= 1000:
        return int(round((x / 1000.0) * screen_w)), int(round((y / 1000.0) * screen_h))
    sx = screen_w / max(frame_w, 1)
    sy = screen_h / max(frame_h, 1)
    return int(round(x * sx)), int(round(y * sy))


class AnnotationOverlay:
    """Capture-excluded click-through overlay with OpenAI-style AI cursor and shapes."""

    def __init__(self, master: tk.Tk) -> None:
        self.master = master
        self.win: Optional[tk.Toplevel] = None
        self.canvas: Optional[tk.Canvas] = None
        self._clear_job: Optional[str] = None
        self._anim_job: Optional[str] = None
        self.screen_w = master.winfo_screenwidth()
        self.screen_h = master.winfo_screenheight()
        self._cursor_x = self.screen_w // 2
        self._cursor_y = self.screen_h // 2

    def _ensure_window(self) -> tk.Canvas:
        if self.win is not None and self.canvas is not None:
            return self.canvas
        win = tk.Toplevel(self.master)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-transparentcolor", TRANSPARENT_KEY)
        win.configure(bg=TRANSPARENT_KEY)
        win.geometry(f"{self.screen_w}x{self.screen_h}+0+0")
        canvas = tk.Canvas(
            win,
            width=self.screen_w,
            height=self.screen_h,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
        )
        canvas.pack(fill="both", expand=True)
        win.update_idletasks()
        self._make_click_through(win)
        exclude_from_capture(win)
        self.win = win
        self.canvas = canvas
        return canvas

    def _make_click_through(self, win: tk.Toplevel) -> None:
        if sys.platform != "win32":
            return
        try:
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
            )
        except Exception:
            pass

    def _draw_ai_cursor(
        self, canvas: tk.Canvas, x: float, y: float, label: str = "Freefall", ripple: float = 0.0
    ) -> None:
        canvas.delete("ai_cursor")
        if ripple > 0.0:
            r = int(10 + ripple * 28)
            canvas.create_oval(
                x - r, y - r, x + r, y + r,
                outline=CYAN, width=max(1, int(3 * (1.0 - ripple))), tags="ai_cursor",
            )
        canvas.create_oval(x - 9, y - 9, x + 9, y + 9, outline="#38bdf8", width=2, tags="ai_cursor")
        pts = [x, y, x + 4, y + 22, x + 10, y + 16, x + 19, y + 14]
        canvas.create_polygon(pts, fill="#f8fafc", outline="#0f172a", width=2, tags="ai_cursor")
        bx1, by1 = x + 18, y + 18
        badge_w = max(58, len(label) * 7 + 16)
        canvas.create_rectangle(
            bx1, by1, bx1 + badge_w, by1 + 20,
            fill="#0f172a", outline="#38bdf8", width=1, tags="ai_cursor",
        )
        canvas.create_text(
            bx1 + badge_w / 2, by1 + 10, text=label, fill="#f8fafc",
            font=("Segoe UI", 8, "bold"), tags="ai_cursor",
        )

    def _animate_cursor_to(
        self, tx: int, ty: int, label: str = "Freefall", click_ripple: bool = False
    ) -> None:
        if self._anim_job is not None:
            self.master.after_cancel(self._anim_job)
            self._anim_job = None
        canvas = self._ensure_window()
        if self.win is not None:
            self.win.deiconify()
            self.win.lift()
        sx, sy = self._cursor_x, self._cursor_y
        steps = 10

        def step(i: int) -> None:
            t = i / steps
            eased = 1.0 - (1.0 - t) ** 3
            cx = sx + (tx - sx) * eased
            cy = sy + (ty - sy) * eased
            self._cursor_x = int(cx)
            self._cursor_y = int(cy)
            ripple = max(0.0, (t - 0.6) / 0.4) if click_ripple else 0.0
            self._draw_ai_cursor(canvas, cx, cy, label=label, ripple=ripple)
            if i < steps:
                self._anim_job = self.master.after(16, lambda: step(i + 1))
            else:
                self._anim_job = None

        step(0)

    def show_annotation(
        self, spec: dict, frame_w: int, frame_h: int, duration_ms: int = 5000
    ) -> None:
        shape = spec.get("shape")
        if shape == "clear":
            self.clear()
            return

        canvas = self._ensure_window()
        canvas.delete("shape")
        if self.win is not None:
            self.win.deiconify()
            self.win.lift()

        if shape == "box":
            x1, y1, x2, y2 = scale_rect(
                spec["x"], spec["y"], spec["w"], spec["h"],
                frame_w, frame_h, self.screen_w, self.screen_h,
            )
            canvas.create_rectangle(x1, y1, x2, y2, outline=CYAN, width=3, tags="shape")
            label = spec.get("label", "").strip()
            if label:
                ty = max(24, y1 - 14)
                canvas.create_rectangle(
                    x1, ty - 12, x1 + max(80, len(label) * 9 + 16), ty + 12,
                    fill=BG, outline=CYAN, width=1, tags="shape",
                )
                canvas.create_text(
                    x1 + 8, ty, text=label, anchor="w",
                    fill=FG, font=("Segoe UI", 10, "bold"), tags="shape",
                )
            self._animate_cursor_to((x1 + x2) // 2, (y1 + y2) // 2, label=label or "Freefall")
        elif shape == "arrow":
            x1, y1 = scale_point(spec["x1"], spec["y1"], frame_w, frame_h, self.screen_w, self.screen_h)
            x2, y2 = scale_point(spec["x2"], spec["y2"], frame_w, frame_h, self.screen_w, self.screen_h)
            canvas.create_line(
                x1, y1, x2, y2, fill=CYAN, width=4, arrow=tk.LAST,
                arrowshape=(16, 20, 7), tags="shape",
            )
            self._animate_cursor_to(x2, y2, label="Look here")
        elif shape == "circle":
            cx, cy = scale_point(spec["x"], spec["y"], frame_w, frame_h, self.screen_w, self.screen_h)
            r = int(spec["r"] * (self.screen_w / max(frame_w, 1)))
            canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline=CYAN, width=3, tags="shape")
            self._animate_cursor_to(cx, cy, label="Here")
        elif shape == "point":
            cx, cy = scale_point(spec["x"], spec["y"], frame_w, frame_h, self.screen_w, self.screen_h)
            self._animate_cursor_to(cx, cy, label="Freefall", click_ripple=True)

        if self._clear_job is not None:
            self.master.after_cancel(self._clear_job)
        self._clear_job = self.master.after(duration_ms, self.clear)

    def clear(self) -> None:
        if self._clear_job is not None:
            self.master.after_cancel(self._clear_job)
            self._clear_job = None
        if self._anim_job is not None:
            self.master.after_cancel(self._anim_job)
            self._anim_job = None
        if self.canvas is not None:
            self.canvas.delete("all")
        if self.win is not None:
            self.win.withdraw()


class PermissionsDialog:
    """First-run onboarding, permissions, speed, custom instructions, and memory reset dialog."""

    def __init__(self, master: tk.Tk, settings: dict, on_done) -> None:
        self.master = master
        self.on_done = on_done
        self.settings = dict(settings)
        self.win = tk.Toplevel(master)
        self.win.title("Freefall Setup & Permissions")
        self.win.configure(bg=BG)
        self.win.attributes("-topmost", True)
        self.win.resizable(False, False)
        exclude_from_capture(self.win)
        self.win.protocol("WM_DELETE_WINDOW", self._allow_and_close)

        frame = tk.Frame(self.win, bg=BG, padx=22, pady=18)
        frame.pack(fill="both", expand=True)

        tk.Label(
            frame, text="Freefall Setup & Permissions", bg=BG, fg=FG,
            font=("Segoe UI", 13, "bold"), anchor="w",
        ).pack(fill="x")
        tk.Label(
            frame,
            text="Grant PC permissions and configure how Freefall behaves.",
            bg=BG, fg=FG_MUTED, font=("Segoe UI", 9), anchor="w",
        ).pack(fill="x", pady=(3, 10))

        self.screen_var = tk.BooleanVar(value=bool(settings.get("screen_access", True)))
        self.input_var = tk.BooleanVar(value=bool(settings.get("input_access", True)))
        self.mic_var = tk.BooleanVar(value=bool(settings.get("mic_access", True)))
        self.browser_var = tk.StringVar(value=str(settings.get("default_browser", "chrome")))
        self.action_speed_var = tk.StringVar(value=str(settings.get("action_speed", "fast")))
        self.theme_var = tk.StringVar(value=str(settings.get("theme", "light")))

        for var, label in (
            (self.screen_var, "Allow Screen Capture (capture-excluded Freefall UI)"),
            (self.input_var, "Allow Keyboard & Mouse Control (Act mode)"),
            (self.mic_var, "Allow Microphone Voice Commands (Ctrl+D)"),
        ):
            tk.Checkbutton(
                frame, text=label, variable=var,
                bg=BG, fg=FG, selectcolor=BG_INPUT,
                activebackground=BG, activeforeground=FG,
                font=("Segoe UI", 9), anchor="w",
            ).pack(fill="x", pady=2)

        row2 = tk.Frame(frame, bg=BG)
        row2.pack(fill="x", pady=(10, 0))
        left_col = tk.Frame(row2, bg=BG)
        left_col.pack(side="left", fill="x", expand=True, padx=(0, 6))
        right_col = tk.Frame(row2, bg=BG)
        right_col.pack(side="right", fill="x", expand=True, padx=(6, 0))

        tk.Label(left_col, text="Default browser:", bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        tk.OptionMenu(left_col, self.browser_var, "chrome", "edge", "firefox").pack(fill="x")

        tk.Label(right_col, text="Action speed:", bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        tk.OptionMenu(right_col, self.action_speed_var, "deliberate", "balanced", "fast").pack(fill="x")

        theme_col = tk.Frame(row2, bg=BG)
        theme_col.pack(side="right", fill="x", expand=True, padx=(6, 0))
        tk.Label(theme_col, text="Glass theme:", bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        tk.OptionMenu(theme_col, self.theme_var, "light", "dark").pack(fill="x")

        tk.Label(
            frame, text="Active Planner Model ('auto' = smart router, or explicit vendor:model):",
            bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(10, 3))
        self.provider_entry = tk.Entry(
            frame, bg=BG_INPUT, fg=FG, insertbackground=FG,
            relief="flat", bd=6, font=("Segoe UI", 9),
        )
        self.provider_entry.insert(0, str(settings.get("provider", "auto")))
        self.provider_entry.pack(fill="x")

        tk.Label(
            frame, text="Custom Instructions (applied to every task):",
            bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(10, 3))
        self.custom_entry = tk.Entry(
            frame, bg=BG_INPUT, fg=FG, insertbackground=FG,
            relief="flat", bd=6, font=("Segoe UI", 9),
        )
        self.custom_entry.insert(0, str(settings.get("custom_instructions", "")))
        self.custom_entry.pack(fill="x")

        tk.Label(
            frame, text="OpenRouter API Key (saved to Windows User environment):",
            bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(10, 3))
        self.key_entry = tk.Entry(
            frame, bg=BG_INPUT, fg=FG, insertbackground=FG,
            relief="flat", bd=6, show="•", font=("Segoe UI", 10),
        )
        self.key_entry.pack(fill="x")
        if load_openrouter_key():
            tk.Label(
                frame, text="✓ OpenRouter API key configured (leave blank to keep).",
                bg=BG, fg=GREEN, font=("Segoe UI", 8), anchor="w",
            ).pack(fill="x", pady=(2, 0))

        tk.Label(
            frame, text="OpenAI API Key (optional, enables gpt-6-luna safety/decisions):",
            bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(8, 3))
        self.openai_key_entry = tk.Entry(
            frame, bg=BG_INPUT, fg=FG, insertbackground=FG,
            relief="flat", bd=6, show="•", font=("Segoe UI", 10),
        )
        self.openai_key_entry.pack(fill="x")
        if load_openai_key():
            tk.Label(
                frame, text="✓ OpenAI API key configured (enables OpenAI STT voice).",
                bg=BG, fg=GREEN, font=("Segoe UI", 8), anchor="w",
            ).pack(fill="x", pady=(2, 0))

        tk.Label(
            frame, text="DeepSeek API Key (optional, coding/reasoning fallback):",
            bg=BG, fg=FG_MUTED, font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(8, 3))
        self.deepseek_key_entry = tk.Entry(
            frame, bg=BG_INPUT, fg=FG, insertbackground=FG,
            relief="flat", bd=6, show="•", font=("Segoe UI", 10),
        )
        self.deepseek_key_entry.pack(fill="x")
        if load_deepseek_key():
            tk.Label(
                frame, text="✓ DeepSeek API key configured.",
                bg=BG, fg=GREEN, font=("Segoe UI", 8), anchor="w",
            ).pack(fill="x", pady=(2, 0))

        tk.Label(
            frame,
            text="Privacy: Close password managers or private apps while Freefall is running.",
            bg=BG_INPUT, fg=AMBER, font=("Segoe UI", 8),
            anchor="w", justify="left", wraplength=390, padx=8, pady=6,
        ).pack(fill="x", pady=(10, 0))

        btn_row = tk.Frame(frame, bg=BG)
        btn_row.pack(fill="x", pady=(14, 0))
        tk.Button(
            btn_row, text="Reset Memory", command=self._reset_memory,
            bg=BG_PILL, fg=FG_MUTED, activebackground=BORDER, activeforeground=FG,
            relief="flat", bd=0, padx=10, pady=7, font=("Segoe UI", 8, "bold"), cursor="hand2",
        ).pack(side="left")

        tk.Button(
            btn_row, text="Allow & Start Freefall", command=self._allow_and_close,
            bg=ACCENT, fg="white", activebackground="#1d4ed8", activeforeground="white",
            relief="flat", bd=0, padx=16, pady=8, font=("Segoe UI", 9, "bold"), cursor="hand2",
        ).pack(side="right")

        self.win.update_idletasks()
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        ww, wh = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        self.win.geometry(f"+{(sw - ww) // 2}+{(sh - wh) // 2}")

    def _reset_memory(self) -> None:
        rows, logs = reset_freefall_memory(runs_dir=RUNS_DIR)
        self.settings["tasks_count"] = 0
        messagebox.showinfo(
            "Freefall Memory Reset",
            f"Cleared {rows} saved task/history records and {logs} session logs.",
            parent=self.win,
        )

    def _allow_and_close(self) -> None:
        entered_key = self.key_entry.get().strip()
        if entered_key:
            save_openrouter_key(entered_key)
        entered_openai = self.openai_key_entry.get().strip()
        if entered_openai:
            save_env_key("OPENAI_API_KEY", entered_openai)
        entered_deepseek = self.deepseek_key_entry.get().strip()
        if entered_deepseek:
            save_env_key("DEEPSEEK_API_KEY", entered_deepseek)
        self.settings.update({
            "permissions_granted": True,
            "default_browser": self.browser_var.get() or "chrome",
            "action_speed": self.action_speed_var.get() or "fast",
            "screen_access": bool(self.screen_var.get()),
            "input_access": bool(self.input_var.get()),
            "mic_access": bool(self.mic_var.get()),
            "provider": self.provider_entry.get().strip() or "auto",
            "theme": self.theme_var.get() or "light",
            "custom_instructions": self.custom_entry.get().strip(),
        })
        save_settings(self.settings)
        self.win.destroy()
        self.on_done(self.settings)


class WindowsVoiceListener:
    """Offline Windows System.Speech listener for zero-key voice commands."""

    def __init__(self, on_phrase, on_error) -> None:
        self.on_phrase = on_phrase
        self.on_error = on_error
        self.proc: Optional[subprocess.Popen[str]] = None
        self.listening = False

    def start(self) -> bool:
        if sys.platform != "win32" or self.listening:
            return False
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine; "
            "$rec.SetInputToDefaultAudioDevice(); "
            "$rec.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
            "Write-Output '__READY__'; [Console]::Out.Flush(); "
            "while ($true) { "
            "  $res = $rec.Recognize(); "
            "  if ($res -and $res.Text) { Write-Output $res.Text; [Console]::Out.Flush() } "
            "}"
        )
        try:
            self.proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", ps_script],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=0x08000000,
            )
            self.listening = True
            threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
            return True
        except Exception as exc:
            self.on_error(f"Voice unavailable: {exc}")
            return False

    def _read(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.strip()
            if not text or text == "__READY__":
                continue
            if "Exception" in text or "No recognizer" in text:
                self.on_error(text)
                continue
            self.on_phrase(text)
        self.listening = False

    def stop(self) -> None:
        self.listening = False
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass
        self.proc = None


class FreefallHUD:
    """OpenAI Sky frosted-glass floating bar controlling Freefall."""

    WIDTH = 620
    BASE_HEIGHT = 188
    PAD_X = 18
    PLACEHOLDER = "Ask Freefall to do something…"

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Freefall")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)

        self.settings = load_settings()
        self.theme: GlassTheme = get_theme(str(self.settings.get("theme", "light")))
        self.acrylic_active = False

        self.mode = tk.StringVar(value="live" if self.settings.get("input_access", True) else "dry-run")
        self.speed_mode = tk.StringVar(value=str(self.settings.get("speed_mode", "fastest")))
        self.safe_checks = tk.BooleanVar(value=bool(self.settings.get("safe_checks", False)))
        self.events: queue.Queue[dict] = queue.Queue()
        self.proc: Optional[subprocess.Popen[str]] = None
        self.running = False
        self.current_task = ""
        self.start_t = 0.0
        self.last_error = ""
        self.frame_w = 1280
        self.frame_h = 720
        self._drag_x = 0
        self._drag_y = 0
        self._hotkey_stop = threading.Event()
        self._pending_restart_task: Optional[str] = None
        self._launch_job: Optional[str] = None
        self._prefs_dialog: Optional[PermissionsDialog] = None
        self.unhealthy_vendors: set[str] = set()
        self._candidate_models: list[tuple[str, str]] = []
        self._active_pair: tuple[str, str] = (DEFAULT_PROVIDER, "local")
        self._enriched_task: str = ""
        self._active_mode: str = "live"
        self._user_stopped: bool = False

        # Visual state
        self._status_text = "Ready"
        self._status_state = "ready"  # ready | busy | mic | error
        self._reply_text = ""
        self._has_placeholder = True
        self._run_pressed = False
        self._hovered_icon: Optional[str] = None
        self._thumb_idx = self._mode_index(self.mode.get())
        self._thumb_pos = float(self._thumb_idx)
        self._thumb_anim_job: Optional[str] = None
        self._pulse_phase = 0.0

        self.overlay = AnnotationOverlay(root)
        self.voice = WindowsVoiceListener(
            on_phrase=lambda text: self.events.put({"kind": "voice_phrase", "text": text}),
            on_error=lambda err: self.events.put({"kind": "error", "text": err}),
        )
        self._build_ui()
        self._apply_window_glass()
        self._position_top_center()
        exclude_from_capture(self.root)
        self._poll_events()
        self._start_global_hotkey()

        self.root.bind_all("<Control-d>", lambda _e: self._toggle_voice())
        self.root.bind_all("<Control-D>", lambda _e: self._toggle_voice())

        if not self.settings.get("permissions_granted") or not load_openrouter_key():
            self.root.after(150, self._open_permissions)

    @staticmethod
    def _mode_index(mode: str) -> int:
        return {"live": 0, "dry-run": 1, "guide": 2}.get(mode, 0)

    def _surface_bg(self) -> str:
        return self.theme.transparent_key if self.acrylic_active else self.theme.panel_bg

    def _apply_window_glass(self) -> None:
        self.acrylic_active = apply_windows_glass(self.root, self.theme)
        bg = self._surface_bg()
        try:
            self.root.attributes("-alpha", 0.87 if self.theme.name == "light" else 0.85)
        except tk.TclError:
            pass
        self.root.configure(bg=bg)
        self.canvas.configure(bg=bg)
        self._redraw_all()

    def _build_ui(self) -> None:
        self.canvas = tk.Canvas(
            self.root,
            width=self.WIDTH,
            height=self.BASE_HEIGHT,
            bg=self.theme.panel_bg,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        # Embedded borderless Entry inside the frosted input field
        self.entry = tk.Entry(
            self.canvas,
            bg=self.theme.field_bg,
            fg=self.theme.text_placeholder,
            insertbackground=self.theme.text,
            relief="flat",
            bd=0,
            font=("Segoe UI", 11),
            highlightthickness=0,
        )
        self.entry.insert(0, self.PLACEHOLDER)
        self.entry.bind("<FocusIn>", self._on_entry_focus_in)
        self.entry.bind("<FocusOut>", self._on_entry_focus_out)
        self.entry.bind("<KeyRelease>", lambda _e: self._draw_input_row())
        self.entry.bind("<Return>", lambda _e: self._on_enter())

        self.canvas.bind("<ButtonPress-1>", self._on_canvas_press)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<Motion>", self._on_canvas_motion)
        self.canvas.bind("<Leave>", lambda _e: self._set_hovered_icon(None))

        self._redraw_all()

    def _has_user_text(self) -> bool:
        return not self._has_placeholder and bool(self.entry.get().strip())

    def _get_entry_text(self) -> str:
        return "" if self._has_placeholder else self.entry.get().strip()

    def _clear_entry(self) -> None:
        self.entry.delete(0, tk.END)
        if self.root.focus_get() != self.entry:
            self._has_placeholder = True
            self.entry.insert(0, self.PLACEHOLDER)
            self.entry.configure(fg=self.theme.text_placeholder)
        else:
            self._has_placeholder = False
            self.entry.configure(fg=self.theme.text)
        self._draw_input_row()

    def _on_entry_focus_in(self, _e: tk.Event) -> None:
        if self._has_placeholder:
            self._has_placeholder = False
            self.entry.delete(0, tk.END)
            self.entry.configure(fg=self.theme.text)
            self._draw_input_row()

    def _on_entry_focus_out(self, _e: tk.Event) -> None:
        if not self.entry.get().strip():
            self._has_placeholder = True
            self.entry.delete(0, tk.END)
            self.entry.insert(0, self.PLACEHOLDER)
            self.entry.configure(fg=self.theme.text_placeholder)
            self._draw_input_row()

    def _redraw_all(self) -> None:
        t = self.theme
        w = self.WIDTH
        reply_h = self._reply_height()
        h = self.BASE_HEIGHT + reply_h
        self.canvas.configure(width=w, height=h)
        self.canvas.delete("all")

        # Outer 1px glass border highlight
        draw_rounded_rect(
            self.canvas, 1, 1, w - 1, h - 1, 22,
            fill=self._surface_bg(), outline=t.panel_border, width=1,
        )

        self._draw_header()
        self._draw_segmented()
        self._draw_input_row()
        self._draw_footer()
        self._draw_reply()

        # Position the Entry inside the input field (between mic and Run button)
        self.entry.configure(bg=t.field_bg, insertbackground=t.text)
        self.entry.configure(fg=t.text_placeholder if self._has_placeholder else t.text)
        self.canvas.create_window(
            self.PAD_X + 48, 123,
            width=w - (self.PAD_X * 2) - 140,
            height=26,
            anchor="w",
            window=self.entry,
        )
        self.root.geometry(f"{w}x{h}")

    def _draw_header(self) -> None:
        t = self.theme
        self.canvas.delete("header")
        y_mid = 29

        # Status dot + soft pulsing ring
        if self._status_state == "busy":
            dot, ring = t.dot_busy, t.dot_busy_ring
        elif self._status_state == "mic":
            dot, ring = t.dot_mic, t.dot_mic_ring
        elif self._status_state == "error":
            dot, ring = t.dot_err, t.dot_mic_ring
        else:
            dot, ring = t.dot_ready, t.dot_ready_ring

        pulse = 0.0
        if self._status_state in {"busy", "mic"}:
            import math
            pulse = 0.5 + 0.5 * math.sin(self._pulse_phase)
        ring_r = 7.5 + pulse * 3.0
        cx = self.PAD_X + 6
        self.canvas.create_oval(
            cx - ring_r, y_mid - ring_r, cx + ring_r, y_mid + ring_r,
            fill=ring, outline="", tags="header",
        )
        self.canvas.create_oval(
            cx - 4.5, y_mid - 4.5, cx + 4.5, y_mid + 4.5,
            fill=dot, outline="", tags="header",
        )

        # Title + 8px gap + status text
        self.canvas.create_text(
            cx + 13, y_mid, text="Freefall", anchor="w",
            fill=t.text, font=("Segoe UI", 11, "bold"), tags="header",
        )
        self.canvas.create_text(
            cx + 75, y_mid, text=self._status_text, anchor="w",
            fill=t.text_muted, font=("Segoe UI", 10), tags="header",
        )

        # Right-side 28x28 ghost icon buttons: gear, minimize, close
        rx = self.WIDTH - self.PAD_X
        self._icon_boxes: dict[str, tuple[int, int, int, int]] = {}
        for key, glyph in (("close", "×"), ("min", "–"), ("gear", "⚙")):
            x1, y1, x2, y2 = rx - 28, y_mid - 14, rx, y_mid + 14
            self._icon_boxes[key] = (x1, y1, x2, y2)
            hovered = self._hovered_icon == key
            if hovered:
                draw_rounded_rect(self.canvas, x1, y1, x2, y2, 8, fill=t.icon_hover_bg, outline="", tags="header")
            self.canvas.create_text(
                (x1 + x2) / 2, y_mid, text=glyph,
                fill=t.text if hovered else t.icon_muted,
                font=("Segoe UI", 12 if key == "close" else 11),
                tags="header",
            )
            rx -= 32

    def _draw_segmented(self) -> None:
        t = self.theme
        self.canvas.delete("segmented")
        x1, y1 = self.PAD_X, 54
        x2, y2 = self.WIDTH - self.PAD_X, 88
        draw_rounded_rect(self.canvas, x1, y1, x2, y2, 17, fill=t.track_bg, outline="", tags="segmented")

        pad = 3
        seg_w = (x2 - x1 - pad * 2) / 3.0
        tx1 = x1 + pad + self._thumb_pos * seg_w
        tx2 = tx1 + seg_w
        # Subtle shadow under white thumb
        draw_rounded_rect(self.canvas, tx1, y1 + pad + 1, tx2, y2 - pad + 1, 14, fill=t.thumb_shadow, outline="", tags="segmented")
        draw_rounded_rect(self.canvas, tx1, y1 + pad, tx2, y2 - pad, 14, fill=t.thumb_bg, outline="", tags="segmented")

        self._mode_boxes: dict[str, tuple[float, float, float, float]] = {}
        for idx, (value, label) in enumerate((("live", "Act"), ("dry-run", "Dry-run"), ("guide", "Guide"))):
            sx1 = x1 + pad + idx * seg_w
            sx2 = sx1 + seg_w
            self._mode_boxes[value] = (sx1, y1, sx2, y2)
            active = self.mode.get() == value
            self.canvas.create_text(
                (sx1 + sx2) / 2, (y1 + y2) / 2,
                text=label,
                fill=t.thumb_text if active else t.text_muted,
                font=("Segoe UI", 10, "bold" if active else "normal"),
                tags="segmented",
            )

    def _draw_input_row(self) -> None:
        t = self.theme
        self.canvas.delete("input_row")
        x1, y1 = self.PAD_X, 100
        x2, y2 = self.WIDTH - self.PAD_X, 146
        draw_rounded_rect(self.canvas, x1, y1 + 1, x2, y2 + 1, 16, fill=t.field_inset, outline="", tags="input_row")
        draw_rounded_rect(self.canvas, x1, y1, x2, y2, 16, fill=t.field_bg, outline=t.field_border, width=1, tags="input_row")

        # Left 34x34 Mic button (crisp vector outline matching OpenAI Sky mockup)
        mx1, my1, mx2, my2 = x1 + 6, y1 + 6, x1 + 40, y1 + 40
        self._mic_box = (mx1, my1, mx2, my2)
        if self.voice.listening:
            draw_rounded_rect(self.canvas, mx1, my1, mx2, my2, 11, fill=t.dot_mic, outline="", tags="input_row")
            mic_fg = "#ffffff"
        else:
            mic_fg = t.icon_muted
        mcx, mcy = (mx1 + mx2) / 2, (my1 + my2) / 2
        # Capsule body
        draw_rounded_rect(self.canvas, mcx - 3, mcy - 8, mcx + 3, mcy + 2, 3, fill="", outline=mic_fg, width=1.6, tags="input_row")
        # U-shaped cradle + stem + base
        self.canvas.create_arc(mcx - 6, mcy - 4, mcx + 6, mcy + 5, start=180, extent=180, style="arc", outline=mic_fg, width=1.6, tags="input_row")
        self.canvas.create_line(mcx, mcy + 5, mcx, mcy + 9, fill=mic_fg, width=1.6, tags="input_row")
        self.canvas.create_line(mcx - 3.5, mcy + 9, mcx + 3.5, mcy + 9, fill=mic_fg, width=1.6, tags="input_row")

        # Right Run / Stop pill button (radius 12px)
        bw, bh = (78, 34) if not self._run_pressed else (75, 32)
        bx2 = x2 - 6
        bx1 = bx2 - bw
        by1 = (y1 + y2 - bh) / 2
        by2 = by1 + bh
        self._run_box = (x2 - 84, y1 + 5, x2 - 5, y2 - 5)

        if self.running:
            btn_bg, btn_fg, btn_label = t.run_bg, t.run_fg, "Stop"
        elif self._has_user_text():
            btn_bg, btn_fg, btn_label = t.run_bg, t.run_fg, "Run"
        else:
            btn_bg, btn_fg, btn_label = t.run_dim_bg, t.run_dim_fg, "Run"

        draw_rounded_rect(self.canvas, bx1, by1, bx2, by2, 12, fill=btn_bg, outline="", tags="input_row")
        self.canvas.create_text(
            (bx1 + bx2) / 2, (by1 + by2) / 2,
            text=btn_label, fill=btn_fg, font=("Segoe UI", 10, "bold"), tags="input_row",
        )

    def _draw_footer(self) -> None:
        t = self.theme
        self.canvas.delete("footer")
        y_mid = 170
        x = self.PAD_X

        # Left key chips: Ctrl + Alt + F summon · Ctrl + D voice · Esc ×2 stop
        items = (
            ("chip", "Ctrl"), ("text", "+"), ("chip", "Alt"), ("text", "+"), ("chip", "F"), ("text", " summon · "),
            ("chip", "Ctrl"), ("text", "+"), ("chip", "D"), ("text", " voice · "),
            ("chip", "Esc"), ("text", " ×2 stop"),
        )
        for kind, val in items:
            if kind == "chip":
                cw = len(val) * 6 + 10
                draw_rounded_rect(self.canvas, x, y_mid - 8, x + cw, y_mid + 10, 5, fill=t.chip_border_bottom, outline="", tags="footer")
                draw_rounded_rect(self.canvas, x, y_mid - 9, x + cw, y_mid + 9, 5, fill=t.chip_bg, outline="", tags="footer")
                self.canvas.create_text(x + cw / 2, y_mid, text=val, fill=t.text, font=("Segoe UI", 8, "bold"), tags="footer")
                x += cw + 3
            else:
                self.canvas.create_text(x + 1, y_mid, text=val, anchor="w", fill=t.text_muted, font=("Segoe UI", 8), tags="footer")
                x += len(val) * 5 + (4 if "·" in val else 2)

        # Right side pills: Safe, Fastest, Tasks: N
        rx = self.WIDTH - self.PAD_X
        safe_on = bool(self.safe_checks.get())
        safe_txt = "Safe: ON" if safe_on else "Safe: OFF"
        sw = 68
        self._safe_box = (rx - sw, y_mid - 12, rx, y_mid + 12)
        draw_rounded_rect(
            self.canvas, rx - sw, y_mid - 12, rx, y_mid + 12, 12,
            fill=t.pill_active_bg if safe_on else t.pill_bg, outline="", tags="footer",
        )
        self.canvas.create_text(
            rx - sw / 2, y_mid, text=safe_txt,
            fill=t.pill_active_fg if safe_on else t.pill_fg,
            font=("Segoe UI", 8, "bold"), tags="footer",
        )
        rx -= sw + 6

        fast_on = self.speed_mode.get() == "fastest"
        fast_txt = "⚡ Fastest" if fast_on else "Normal"
        fw = 70 if fast_on else 58
        self._speed_box = (rx - fw, y_mid - 12, rx, y_mid + 12)
        draw_rounded_rect(
            self.canvas, rx - fw, y_mid - 12, rx, y_mid + 12, 12,
            fill=t.pill_active_bg if fast_on else t.pill_bg, outline="", tags="footer",
        )
        self.canvas.create_text(
            rx - fw / 2, y_mid, text=fast_txt,
            fill=t.pill_active_fg if fast_on else t.pill_fg,
            font=("Segoe UI", 8, "bold"), tags="footer",
        )
        rx -= fw + 10

        count = int(self.settings.get("tasks_count", 0))
        self.canvas.create_text(
            rx, y_mid, text=f"Tasks: {count}", anchor="e",
            fill=t.text_muted, font=("Segoe UI", 8, "bold"), tags="footer",
        )

    def _reply_height(self) -> int:
        if not self._reply_text:
            return 0
        lines = max(1, (len(self._reply_text) // 76) + 1)
        return min(96, 18 + lines * 16) + 10

    def _draw_reply(self) -> None:
        self.canvas.delete("reply")
        rh = self._reply_height()
        if rh <= 0:
            return
        t = self.theme
        x1, y1 = self.PAD_X, self.BASE_HEIGHT - 2
        x2, y2 = self.WIDTH - self.PAD_X, self.BASE_HEIGHT + rh - 10
        draw_rounded_rect(self.canvas, x1, y1, x2, y2, 12, fill=t.reply_bg, outline="", tags="reply")
        self.canvas.create_text(
            x1 + 10, (y1 + y2) / 2,
            text=self._reply_text,
            anchor="w",
            width=x2 - x1 - 20,
            fill=t.text,
            font=("Segoe UI", 9),
            tags="reply",
        )

    def _set_hovered_icon(self, key: Optional[str]) -> None:
        if key != self._hovered_icon:
            self._hovered_icon = key
            self._draw_header()

    def _hit(self, box: tuple[float, float, float, float], x: float, y: float) -> bool:
        return box[0] <= x <= box[2] and box[1] <= y <= box[3]

    def _on_canvas_motion(self, event: tk.Event) -> None:
        hit_icon = None
        for key, box in self._icon_boxes.items():
            if self._hit(box, event.x, event.y):
                hit_icon = key
                break
        self._set_hovered_icon(hit_icon)
        over_interactive = bool(hit_icon) or self._hit(self._mic_box, event.x, event.y) or self._hit(self._run_box, event.x, event.y) or self._hit(self._speed_box, event.x, event.y) or self._hit(self._safe_box, event.x, event.y) or any(self._hit(b, event.x, event.y) for b in self._mode_boxes.values())
        self.canvas.configure(cursor="hand2" if over_interactive else "")

    def _on_canvas_press(self, event: tk.Event) -> None:
        x, y = event.x, event.y
        for key, box in self._icon_boxes.items():
            if self._hit(box, x, y):
                if key == "close":
                    self._quit()
                elif key == "min":
                    self._minimize()
                elif key == "gear":
                    self._open_permissions()
                return
        for mode_val, box in self._mode_boxes.items():
            if self._hit(box, x, y):
                self._set_mode(mode_val)
                return
        if self._hit(self._mic_box, x, y):
            self._toggle_voice()
            return
        if self._hit(self._run_box, x, y):
            self._run_pressed = True
            self._draw_input_row()
            return
        if self._hit(self._speed_box, x, y):
            self._toggle_speed()
            return
        if self._hit(self._safe_box, x, y):
            self._toggle_safe()
            return
        if y < 54:
            self._start_drag(event)

    def _on_canvas_release(self, event: tk.Event) -> None:
        if self._run_pressed:
            self._run_pressed = False
            self._draw_input_row()
            if self._hit(self._run_box, event.x, event.y):
                self._on_action_btn()

    def _refresh_footer_hint(self) -> None:
        self._draw_footer()

    def _position_top_center(self) -> None:
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        self.root.geometry(f"{self.WIDTH}x{self.BASE_HEIGHT + self._reply_height()}+{(sw - self.WIDTH) // 2}+14")

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def _on_drag(self, event: tk.Event) -> None:
        if event.y < 54:
            self.root.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _minimize(self) -> None:
        self.root.overrideredirect(False)
        self.root.iconify()
        self.root.bind("<Map>", self._on_restore, add="+")

    def _on_restore(self, _e: tk.Event) -> None:
        if self.root.state() == "normal":
            self.root.unbind("<Map>")
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", True)
            self._apply_window_glass()
            exclude_from_capture(self.root)

    def _quit(self) -> None:
        self._hotkey_stop.set()
        self.voice.stop()
        self._stop_task()
        self.overlay.clear()
        self.root.destroy()

    def _set_mode(self, mode: str) -> None:
        self.mode.set(mode)
        target = float(self._mode_index(mode))
        if self._thumb_anim_job is not None:
            self.root.after_cancel(self._thumb_anim_job)
            self._thumb_anim_job = None
        start = self._thumb_pos
        if abs(target - start) < 0.01:
            self._thumb_pos = target
            self._draw_segmented()
            return

        duration_ms = 320.0
        t0 = time.monotonic()

        def step() -> None:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            frac = min(1.0, elapsed_ms / duration_ms)
            eased = cubic_bezier(frac, 0.32, 0.72, 0.24, 1.0)
            self._thumb_pos = start + (target - start) * eased
            self._draw_segmented()
            if frac < 1.0:
                self._thumb_anim_job = self.root.after(16, step)
            else:
                self._thumb_pos = target
                self._thumb_anim_job = None

        step()

    def _toggle_speed(self) -> None:
        nxt = "normal" if self.speed_mode.get() == "fastest" else "fastest"
        self.speed_mode.set(nxt)
        self.settings["speed_mode"] = nxt
        save_settings(self.settings)
        self._draw_footer()

    def _toggle_safe(self) -> None:
        nxt = not bool(self.safe_checks.get())
        self.safe_checks.set(nxt)
        self.settings["safe_checks"] = nxt
        save_settings(self.settings)
        self._draw_footer()

    def _toggle_voice(self) -> None:
        if self.voice.listening:
            self.voice.stop()
            self._set_status("Ready", self.theme.dot_ready)
            self._draw_input_row()
            return
        if not self.settings.get("mic_access", True):
            self._show_reply("Microphone permission is disabled. Enable it in ⚙ Settings.")
            return
        if self.voice.start():
            self._set_status("Listening…", self.theme.dot_mic)
            self._draw_input_row()
            self._show_reply("Listening — speak naturally (Ctrl+D to mute).")

    def _start_global_hotkey(self) -> None:
        if sys.platform != "win32":
            return

        def loop() -> None:
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            msg = wintypes.MSG()
            if not user32.RegisterHotKey(None, 1, 0x0002 | 0x0001, 0x46):  # Ctrl+Alt+F
                return
            try:
                while not self._hotkey_stop.is_set():
                    if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == 0x0312 and msg.wParam == 1:
                            self.events.put({"kind": "summon"})
                    else:
                        time.sleep(0.05)
            finally:
                user32.UnregisterHotKey(None, 1)

        threading.Thread(target=loop, daemon=True).start()

    def _open_permissions(self) -> None:
        if self._prefs_dialog is not None:
            try:
                if self._prefs_dialog.win.winfo_exists():
                    self._prefs_dialog.win.lift()
                    return
            except tk.TclError:
                pass
        self._prefs_dialog = PermissionsDialog(self.root, self.settings, self._on_permissions_saved)

    def _on_permissions_saved(self, new_settings: dict) -> None:
        self._prefs_dialog = None
        self.settings = new_settings
        self.theme = get_theme(str(new_settings.get("theme", "light")))
        self._apply_window_glass()
        if not new_settings.get("input_access", True):
            self._set_mode("dry-run")
        self._refresh_footer_hint()
        if load_openrouter_key() or load_deepseek_key() or load_openai_key():
            self._set_status("Ready", self.theme.dot_ready)
            self._show_reply(
                f"Setup complete · Default browser: {new_settings.get('default_browser', 'chrome').title()}"
            )
        else:
            self._set_status("No API key", self.theme.dot_err)
            self._show_reply("No API key configured. Click ⚙ to add one.")

    def _running_status_text(self) -> str:
        return {"live": "Acting…", "dry-run": "Dry-running…", "guide": "Guiding…"}.get(self.mode.get(), "Acting…")

    def _set_status(self, text: str, _color: str = "") -> None:
        self._status_text = text
        if text == "Listening…":
            self._status_state = "mic"
        elif any(k in text for k in ("Acting", "Dry-running", "Guiding", "Thinking", "Opening", "Switching")):
            self._status_state = "busy"
        elif any(k in text for k in ("Error", "No API")):
            self._status_state = "error"
        else:
            self._status_state = "ready"
        self._draw_header()

    def _show_reply(self, text: str) -> None:
        self._reply_text = text or ""
        self._redraw_all()

    def _on_enter(self) -> None:
        task = self._get_entry_text()
        if not task:
            return
        if self.running:
            steered = f"Original goal: {self.current_task} | User correction: {task}"
            self._pending_restart_task = steered
            self._stop_task()
            return
        self._start_task(task)

    def _on_action_btn(self) -> None:
        if self.running:
            self._pending_restart_task = None
            self._stop_task()
            return
        task = self._get_entry_text()
        if task:
            self._start_task(task)

    def _start_task(self, task: str) -> None:
        mode = self.mode.get()
        if mode == "live" and not self.settings.get("input_access", True):
            mode = "dry-run"
            self._set_mode("dry-run")

        default_browser = str(self.settings.get("default_browser", "chrome"))
        custom_instr = str(self.settings.get("custom_instructions", "")).strip().replace("\n", " ")
        action_speed = str(self.settings.get("action_speed", "fast"))
        if action_speed != "fast":
            custom_instr = f"{custom_instr} Use {action_speed} pacing between steps.".strip()

        self.settings["tasks_count"] = int(self.settings.get("tasks_count", 0)) + 1
        save_settings(self.settings)
        self._refresh_footer_hint()

        if mode == "live":
            fast_msg = try_fast_open(task, default_browser=default_browser)
            if fast_msg is not None:
                self._set_status("Done", GREEN)
                self._show_reply(fast_msg)
                return

        api_key = load_openrouter_key()
        deepseek_key = load_deepseek_key()
        openai_key = load_openai_key()
        if not (api_key or deepseek_key or openai_key):
            self._set_status("No API key", RED)
            self._show_reply("No API key configured. Click ⚙ to add OpenRouter, DeepSeek, or OpenAI.")
            return
        if not FREEFALL_EXE.exists():
            self._set_status("CLI missing", RED)
            self._show_reply(f"Could not find {FREEFALL_EXE}")
            return

        self.overlay.clear()
        clear_stale_tasks()
        self.current_task = task
        self._user_stopped = False

        preferred_provider = str(self.settings.get("provider", "auto") or "auto")
        self._candidate_models = select_models_for_task(
            task,
            has_openrouter=bool(api_key),
            has_deepseek=bool(deepseek_key),
            has_openai=bool(openai_key),
            preferred_provider=preferred_provider,
            unhealthy_vendors=self.unhealthy_vendors,
            safe_checks=bool(self.safe_checks.get()),
        )
        if not self._candidate_models:
            self.unhealthy_vendors.clear()
            self._candidate_models = select_models_for_task(
                task,
                has_openrouter=bool(api_key),
                has_deepseek=bool(deepseek_key),
                has_openai=bool(openai_key),
                preferred_provider=preferred_provider,
                safe_checks=bool(self.safe_checks.get()),
            )

        planner_task = task
        delay_ms = 0
        if mode == "live":
            planner_task, focus_note = prepare_multitask_context(
                task, default_browser=default_browser
            )
            if focus_note:
                self._show_reply(focus_note)
                note_l = focus_note.lower()
                if "gmail" in note_l or "chrome profile" in note_l:
                    delay_ms = 2200
                elif "youtube" in note_l:
                    delay_ms = 1100
                else:
                    delay_ms = 250

        self.running = True
        self.start_t = time.monotonic()
        self.last_error = ""
        self._draw_input_row()
        self._set_status("Opening…" if delay_ms else self._running_status_text(), AMBER)
        if not delay_ms:
            self._show_reply(f"Working on: {task}")

        windows_hint = format_open_windows_hint(
            list_open_windows(),
            default_browser=default_browser,
            custom_instructions=custom_instr,
        )
        enriched_task = f"{planner_task}\n[{windows_hint}]"
        if mode == "guide":
            enriched_task = (
                f"{task} (guide only: explain step-by-step and draw box/arrow/circle to show where)"
                f"\n[{windows_hint}]"
            )
        self._enriched_task = enriched_task
        self._active_mode = mode
        self._dispatched_any = False

        if delay_ms > 0:
            self._launch_job = self.root.after(delay_ms, self._launch_next_candidate)
        else:
            self._launch_next_candidate()

    def _launch_next_candidate(self) -> None:
        self._launch_job = None
        if not self.running or not self._candidate_models:
            return
        provider, decider = self._candidate_models.pop(0)
        self._active_pair = (provider, decider)
        cmd = build_run_command(
            task_text=self._enriched_task,
            mode=self._active_mode,
            speed_mode=self.speed_mode.get(),
            safe_checks=bool(self.safe_checks.get()),
            provider=provider,
            decider=decider,
        )
        env = os.environ.copy()
        openrouter_key = load_openrouter_key()
        openai_key = load_openai_key()
        deepseek_key = load_deepseek_key()
        if openrouter_key:
            env["OPENROUTER_API_KEY"] = openrouter_key
        if openai_key:
            env["OPENAI_API_KEY"] = openai_key
        if deepseek_key:
            env["DEEPSEEK_API_KEY"] = deepseek_key
        env["PYTHONUNBUFFERED"] = "1"
        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_DIR),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=0,
                creationflags=0x08000000 if sys.platform == "win32" else 0,
            )
        except OSError as exc:
            self.running = False
            self._draw_input_row()
            self._set_status("Error", RED)
            self._show_reply(f"Failed to launch Freefall: {exc}")
            return
        self._set_status(self._running_status_text(), AMBER)
        threading.Thread(target=self._reader_loop, args=(self.proc,), daemon=True).start()

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        """Read stdout char-by-char so un-newlined [confirm] prompts never deadlock."""
        assert proc.stdout is not None
        buf = ""
        while True:
            ch = proc.stdout.read(1)
            if not ch:
                if buf.strip():
                    ev = parse_stream_line(buf)
                    if ev is not None:
                        self.events.put(ev)
                break
            if ch == "\n":
                ev = parse_stream_line(buf)
                if ev is not None:
                    self.events.put(ev)
                buf = ""
            else:
                buf += ch
                if "[y/N]" in buf:
                    ev = parse_stream_line(buf)
                    if ev is not None:
                        self.events.put(ev)
                    buf = ""
        code = proc.wait()
        self.events.put({"kind": "exit", "code": code})

    def _stop_task(self) -> None:
        self._user_stopped = True
        self._candidate_models.clear()
        if self._launch_job is not None:
            try:
                self.root.after_cancel(self._launch_job)
            except tk.TclError:
                pass
            self._launch_job = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass
        self.overlay.clear()
        self.running = False
        self._draw_input_row()
        self._set_status("Ready", self.theme.dot_ready)

    def _poll_events(self) -> None:
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(ev)

        if self.running or self.voice.listening:
            self._pulse_phase += 0.35
            if self.running:
                elapsed = time.monotonic() - self.start_t
                base = self._running_status_text()
                self._status_text = f"{base} ({elapsed:.1f}s)"
            self._draw_header()

        self.root.after(40, self._poll_events)

    def _handle_event(self, ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "frame":
            self.frame_w = ev["frame_w"]
            self.frame_h = ev["frame_h"]
        elif kind == "cmd":
            self._dispatched_any = True
            self._set_status(self._running_status_text(), CYAN)
            if "overlay" in ev:
                self.overlay.show_annotation(ev["overlay"], self.frame_w, self.frame_h)
            self._show_reply(ev.get("text") or ev["cmd"])
        elif kind == "say" or kind == "result":
            self._show_reply(ev["text"])
        elif kind == "confirm":
            allow = messagebox.askyesno(
                "Freefall Safety Check",
                f"Allow this sensitive action?\n\n{ev['prompt']}",
                parent=self.root,
            )
            if self.proc is not None and self.proc.stdin is not None and self.proc.poll() is None:
                try:
                    self.proc.stdin.write("y\n" if allow else "n\n")
                    self.proc.stdin.flush()
                except OSError:
                    pass
        elif kind == "voice_phrase":
            phrase = ev["text"].strip()
            if not phrase:
                return
            self._has_placeholder = False
            self.entry.delete(0, tk.END)
            self.entry.insert(0, phrase)
            self.entry.configure(fg=self.theme.text)
            self._draw_input_row()
            if phrase.lower() in {"stop", "stop freefall", "cancel"}:
                self._pending_restart_task = None
                self._stop_task()
            elif self.running:
                self._pending_restart_task = f"Original goal: {self.current_task} | Voice update: {phrase}"
                self._stop_task()
            else:
                self._start_task(phrase)
        elif kind == "error":
            self.last_error = ev["text"]
            self._show_reply(ev["text"])
            self._set_status("Error", RED)
        elif kind == "summon":
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            exclude_from_capture(self.root)
            self.entry.focus_force()
        elif kind == "exit":
            code = ev.get("code", 0)
            self.proc = None
            if self._pending_restart_task:
                self.running = False
                self._draw_input_row()
                nxt = self._pending_restart_task
                self._pending_restart_task = None
                self._start_task(nxt)
                return
            # Auto-fallback to next healthy model if current provider errored before acting.
            if code != 0 and not self._user_stopped and not getattr(self, "_dispatched_any", False) and self._candidate_models:
                err_l = self.last_error.lower()
                failed_provider = self._active_pair[0].split(":", 1)[0].lower()
                if any(tok in err_l for tok in ("402", "insufficient balance", "no credits", "429", "providererror")):
                    self.unhealthy_vendors.add(failed_provider)
                    self._candidate_models = [
                        (p, d) for (p, d) in self._candidate_models
                        if p.split(":", 1)[0].lower() not in self.unhealthy_vendors
                    ]
                if self._candidate_models:
                    nxt_p, _ = self._candidate_models[0]
                    self.last_error = ""
                    self._set_status("Switching model…", AMBER)
                    self._show_reply(f"Recovering via fallback model ({nxt_p})…")
                    self._launch_next_candidate()
                    return
            self.running = False
            self._draw_input_row()
            if code == 0:
                self._clear_entry()
                self._set_status("Ready", self.theme.dot_ready)
            else:
                if self.last_error:
                    self._show_reply(self.last_error)
                self._set_status(f"Stopped ({code})", AMBER)


def main() -> int:
    root = tk.Tk()
    FreefallHUD(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
