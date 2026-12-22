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

from freefall.engine import (
    DurableAgentRunner,
    PermissionPolicy,
    TaskManager,
    TaskStateStore,
    analyze_intent,
    is_on_screen_coding_task,
    resolve_task_workspace,
)
from freefall.hud_theme import (
    TOKENS,
    apply_windows_rounded_corners,
    draw_app_icon,
    draw_fluent_toggle,
    draw_ghost_icon,
    draw_primary_button,
    draw_rounded_rect,
    draw_secondary_button,
    draw_small_toggle,
    draw_text_field,
)
from freefall.win_apps import (
    CODING_TASK_RE,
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


def build_child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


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
    max_tokens = "4096" if (CODING_TASK_RE.search(task_text) or is_on_screen_coding_task(task_text)) else "2048"
    chosen_decider = decider if decider is not None else default_decider()
    cmd = [
        str(freefall_exe),
        "run",
        "--provider", provider,
        "--decider", chosen_decider,
        "--fps", fps,
        "--max-turns", max_turns,
        "--max-tokens", max_tokens,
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
        or re.match(r"^(?:[A-Za-z_]\w*\.)*(?:[A-Za-z_]\w*(?:Error|Exception)|Exception|SystemExit|KeyboardInterrupt)(?::|$)", text)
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
    """Native Windows 11 Fluent Setup & Permissions window reusing shared TOKENS."""

    WIDTH = 560
    PAD_X = 28

    def __init__(self, master: tk.Tk, settings: dict, on_done) -> None:
        self.master = master
        self.on_done = on_done
        self.settings = dict(settings)
        self.t = TOKENS

        self.win = tk.Toplevel(master)
        self.win.title("Freefall Setup & Permissions")
        self.win.overrideredirect(True)
        self.win.configure(bg=self.t.window_bg)
        self.win.attributes("-topmost", True)
        exclude_from_capture(self.win)
        apply_windows_rounded_corners(self.win)
        self.win.protocol("WM_DELETE_WINDOW", self._allow_and_close)

        self.screen_var = tk.BooleanVar(value=bool(settings.get("screen_access", True)))
        self.input_var = tk.BooleanVar(value=bool(settings.get("input_access", True)))
        self.mic_var = tk.BooleanVar(value=bool(settings.get("mic_access", True)))
        self.browser_var = tk.StringVar(value=str(settings.get("default_browser", "chrome")))
        self.action_speed_var = tk.StringVar(value=str(settings.get("action_speed", "fast")))

        self._drag_x = 0
        self._drag_y = 0
        self._maximized = False
        self._hovered_cap: Optional[str] = None
        self._hovered_toggle: Optional[str] = None
        self._btn_state: dict[str, str] = {"reset": "normal", "allow": "normal"}
        self._focused_field: Optional[str] = None
        self._field_boxes: dict[str, tuple[float, float, float, float]] = {}

        # Title bar + scrollable content frame inside 1px #D6D6D6 border
        outer = tk.Frame(self.win, bg=self.t.border_window, padx=1, pady=1)
        outer.pack(fill="both", expand=True)
        shell = tk.Frame(outer, bg=self.t.window_bg)
        shell.pack(fill="both", expand=True)

        self.title_canvas = tk.Canvas(
            shell, width=self.WIDTH - 2, height=32, bg=self.t.window_bg, highlightthickness=0, bd=0,
        )
        self.title_canvas.pack(fill="x")
        self.title_canvas.bind("<ButtonPress-1>", self._on_title_press)
        self.title_canvas.bind("<B1-Motion>", self._on_title_drag)
        self.title_canvas.bind("<Motion>", self._on_title_motion)
        self.title_canvas.bind("<Leave>", lambda _e: self._set_hovered_cap(None))

        # Body area (scrollable if screen height < content height)
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        max_h = min(980, sh - 40)
        body_wrap = tk.Frame(shell, bg=self.t.window_bg)
        body_wrap.pack(fill="both", expand=True)

        self.body_canvas = tk.Canvas(
            body_wrap, width=self.WIDTH - 2, height=max_h - 34,
            bg=self.t.window_bg, highlightthickness=0, bd=0,
        )
        self.body_canvas.pack(side="left", fill="both", expand=True)
        self.body_canvas.bind("<ButtonPress-1>", self._on_body_press)
        self.body_canvas.bind("<ButtonRelease-1>", self._on_body_release)
        self.body_canvas.bind("<Motion>", self._on_body_motion)
        self.body_canvas.bind_all("<MouseWheel>", self._on_mousewheel, add="+")

        self._create_inputs()
        self._draw_titlebar()
        self._draw_body()

        ww = self.WIDTH
        wh = min(self._content_h + 34, max_h)
        self.body_canvas.configure(scrollregion=(0, 0, ww - 2, self._content_h))
        self.win.geometry(f"{ww}x{wh}+{(sw - ww) // 2}+{(sh - wh) // 2}")

    def _create_inputs(self) -> None:
        t = self.t
        bc = self.body_canvas

        def make_entry(initial: str = "", placeholder: str = "", is_password: bool = False) -> tuple[tk.Entry, dict]:
            state = {"placeholder": placeholder, "is_ph": bool(placeholder and not initial), "pw": is_password}
            e = tk.Entry(
                bc, bg=t.card_bg, fg=t.text_placeholder if state["is_ph"] else t.text_primary,
                insertbackground=t.text_primary, relief="flat", bd=0,
                font=(t.font_family, 10), highlightthickness=0,
                show="" if state["is_ph"] else ("•" if is_password else ""),
            )
            if initial:
                e.insert(0, initial)
            elif placeholder:
                e.insert(0, placeholder)
            return e, state

        self.provider_entry, self._prov_ph = make_entry(str(self.settings.get("provider", "auto")))
        self.key_entry, self._or_ph = make_entry("", "Paste a new key to replace the saved one", True)
        self.openai_key_entry, self._oa_ph = make_entry("", "Paste a new key to replace the saved one", True)
        self.deepseek_key_entry, self._ds_ph = make_entry("", "Paste a new key to replace the saved one", True)

        for name, entry, ph in (
            ("provider", self.provider_entry, self._prov_ph),
            ("or_key", self.key_entry, self._or_ph),
            ("oa_key", self.openai_key_entry, self._oa_ph),
            ("ds_key", self.deepseek_key_entry, self._ds_ph),
        ):
            entry.bind("<FocusIn>", lambda _e, n=name, w=entry, p=ph: self._entry_in(n, w, p))
            entry.bind("<FocusOut>", lambda _e, n=name, w=entry, p=ph: self._entry_out(n, w, p))

        # Custom instructions textarea
        self._custom_ph = "e.g. Always ask before sending email"
        init_custom = str(self.settings.get("custom_instructions", ""))
        self._custom_is_ph = not bool(init_custom)
        self.custom_text = tk.Text(
            bc, bg=t.card_bg, fg=t.text_placeholder if self._custom_is_ph else t.text_primary,
            insertbackground=t.text_primary, relief="flat", bd=0,
            font=(t.font_family, 10), highlightthickness=0, wrap="word", height=3,
        )
        self.custom_text.insert("1.0", init_custom or self._custom_ph)
        self.custom_text.bind("<FocusIn>", self._custom_in)
        self.custom_text.bind("<FocusOut>", self._custom_out)

        # Native Fluent-styled OptionMenus
        def make_menu(var: tk.StringVar, *opts: str) -> tk.OptionMenu:
            m = tk.OptionMenu(bc, var, *opts)
            m.configure(
                bg=t.card_bg, fg=t.text_primary, activebackground=t.secondary_hover,
                activeforeground=t.text_primary, relief="flat", bd=0,
                highlightthickness=0, font=(t.font_family, 10), anchor="w",
            )
            m["menu"].configure(bg=t.card_bg, fg=t.text_primary, font=(t.font_family, 10))
            return m

        self.browser_menu = make_menu(self.browser_var, "chrome", "edge", "firefox")
        self.speed_menu = make_menu(self.action_speed_var, "deliberate", "balanced", "fast")

    def _entry_in(self, name: str, w: tk.Entry, ph: dict) -> None:
        self._focused_field = name
        if ph["is_ph"]:
            ph["is_ph"] = False
            w.delete(0, tk.END)
            w.configure(fg=self.t.text_primary, show="•" if ph["pw"] else "")
        self._redraw_field_borders()

    def _entry_out(self, name: str, w: tk.Entry, ph: dict) -> None:
        if self._focused_field == name:
            self._focused_field = None
        if not w.get().strip() and ph["placeholder"]:
            ph["is_ph"] = True
            w.configure(show="", fg=self.t.text_placeholder)
            w.delete(0, tk.END)
            w.insert(0, ph["placeholder"])
        self._redraw_field_borders()

    def _custom_in(self, _e: tk.Event) -> None:
        self._focused_field = "custom"
        if self._custom_is_ph:
            self._custom_is_ph = False
            self.custom_text.delete("1.0", tk.END)
            self.custom_text.configure(fg=self.t.text_primary)
        self._redraw_field_borders()

    def _custom_out(self, _e: tk.Event) -> None:
        if self._focused_field == "custom":
            self._focused_field = None
        if not self.custom_text.get("1.0", tk.END).strip():
            self._custom_is_ph = True
            self.custom_text.delete("1.0", tk.END)
            self.custom_text.insert("1.0", self._custom_ph)
            self.custom_text.configure(fg=self.t.text_placeholder)
        self._redraw_field_borders()

    def _redraw_field_borders(self) -> None:
        self.body_canvas.delete("field_box")
        for name, box in self._field_boxes.items():
            draw_text_field(
                self.body_canvas, *box,
                focused=(self._focused_field == name),
                t=self.t, tags="field_box",
            )
        self.body_canvas.tag_lower("field_box")

    def _draw_titlebar(self) -> None:
        t = self.t
        c = self.title_canvas
        c.delete("all")
        draw_app_icon(c, 12, 7, 18, t=t)
        c.create_text(
            38, 16, text="Freefall Setup & Permissions", anchor="w",
            fill=t.text_primary, font=(t.font_family, 9),
        )
        rx = self.WIDTH - 2
        self._cap_boxes: dict[str, tuple[int, int, int, int]] = {}
        for key, glyph in (("close", "×"), ("max", "□"), ("min", "–")):
            x1, y1, x2, y2 = rx - 42, 2, rx, 30
            self._cap_boxes[key] = (x1, y1, x2, y2)
            hovered = self._hovered_cap == key
            if hovered:
                bg = t.danger if key == "close" else t.ghost_hover
                fg = "#FFFFFF" if key == "close" else t.text_primary
                c.create_rectangle(x1, y1, x2, y2, fill=bg, outline="")
            else:
                fg = t.text_primary
            c.create_text((x1 + x2) / 2, 16, text=glyph, fill=fg, font=(t.font_family, 10))
            rx -= 42

    def _draw_body(self) -> None:
        t = self.t
        c = self.body_canvas
        c.delete("all")
        self._field_boxes.clear()
        self._toggle_boxes: dict[str, tuple[float, float, float, float]] = {}

        x1 = self.PAD_X
        x2 = self.WIDTH - self.PAD_X - 2
        cw = x2 - x1
        y = 8

        # Page header
        c.create_text(x1, y, text="Setup & Permissions", anchor="nw", fill=t.text_primary, font=(t.font_family, 18, "bold"))
        y += 32
        c.create_text(
            x1, y, text="Grant PC permissions and configure how Freefall behaves.",
            anchor="nw", fill=t.text_secondary, font=(t.font_family, 10),
        )
        y += 38

        # Section: Permissions
        c.create_text(x1, y, text="Permissions", anchor="nw", fill=t.text_primary, font=(t.font_family, 10, "bold"))
        y += 24
        perm_rows = (
            ("screen", self.screen_var, "Screen capture", "Freefall's own window is excluded from captures"),
            ("input", self.input_var, "Keyboard and mouse control", "Required for Act mode"),
            ("mic", self.mic_var, "Microphone voice commands", "Press Ctrl+D to talk to Freefall"),
        )
        row_h = 54
        card_h = row_h * len(perm_rows)
        draw_rounded_rect(c, x1, y, x2, y + card_h, t.radius_card, fill=t.card_bg, outline=t.border_card, width=1)
        for idx, (key, var, title, desc) in enumerate(perm_rows):
            ry = y + idx * row_h
            if idx > 0:
                c.create_line(x1 + 1, ry, x2 - 1, ry, fill=t.divider_row, width=1)
            c.create_text(x1 + 18, ry + 10, text=title, anchor="nw", fill=t.text_primary, font=(t.font_family, 10))
            c.create_text(x1 + 18, ry + 30, text=desc, anchor="nw", fill=t.text_secondary, font=(t.font_family, 9))
            tx, ty = x2 - 58, ry + 17
            self._toggle_boxes[key] = (tx - 4, ty - 4, tx + 44, ty + 24)
            draw_fluent_toggle(c, tx, ty, bool(var.get()), hovered=(self._hovered_toggle == key), t=t)
        y += card_h + 20

        # Section: Behavior
        c.create_text(x1, y, text="Behavior", anchor="nw", fill=t.text_primary, font=(t.font_family, 10, "bold"))
        y += 24

        col_w = (cw - 14) / 2.0
        c.create_text(x1, y, text="Default browser", anchor="nw", fill=t.text_primary, font=(t.font_family, 10))
        c.create_text(x1 + col_w + 14, y, text="Action speed", anchor="nw", fill=t.text_primary, font=(t.font_family, 10))
        y += 22
        self._field_boxes["browser"] = (x1, y, x1 + col_w, y + 32)
        self._field_boxes["speed"] = (x1 + col_w + 14, y, x2, y + 32)
        c.create_window(x1 + 4, y + 16, width=col_w - 8, height=26, anchor="w", window=self.browser_menu)
        c.create_window(x1 + col_w + 18, y + 16, width=col_w - 8, height=26, anchor="w", window=self.speed_menu)
        y += 44

        c.create_text(
            x1, y,
            text='Active planner model ("auto" uses the smart router, or enter vendor:model)',
            anchor="nw", fill=t.text_primary, font=(t.font_family, 10),
        )
        y += 22
        self._field_boxes["provider"] = (x1, y, x2, y + 34)
        c.create_window(x1 + 10, y + 17, width=cw - 20, height=24, anchor="w", window=self.provider_entry)
        y += 46

        c.create_text(x1, y, text="Custom instructions (applied to every task)", anchor="nw", fill=t.text_primary, font=(t.font_family, 10))
        y += 22
        self._field_boxes["custom"] = (x1, y, x2, y + 62)
        c.create_window(x1 + 10, y + 31, width=cw - 20, height=50, anchor="w", window=self.custom_text)
        y += 84

        # Section: API keys
        c.create_text(x1, y, text="API keys", anchor="nw", fill=t.text_primary, font=(t.font_family, 10, "bold"))
        y += 24

        key_specs = (
            ("or_key", self.key_entry, "OpenRouter (saved to your Windows user environment)",
             bool(load_openrouter_key()), "A key is already configured. Leave this blank to keep it."),
            ("oa_key", self.openai_key_entry, "OpenAI (optional — enables gpt-6-luna safety checks and decisions)",
             bool(load_openai_key()), "A key is already configured. Voice uses OpenAI speech-to-text."),
            ("ds_key", self.deepseek_key_entry, "DeepSeek (optional — coding and reasoning fallback)",
             bool(load_deepseek_key()), "A key is already configured."),
        )
        for fname, widget, label, is_set, ok_msg in key_specs:
            c.create_text(x1, y, text=label, anchor="nw", fill=t.text_primary, font=(t.font_family, 10))
            y += 22
            self._field_boxes[fname] = (x1, y, x2, y + 34)
            c.create_window(x1 + 10, y + 17, width=cw - 20, height=24, anchor="w", window=widget)
            y += 38
            if is_set:
                c.create_text(x1 + 2, y, text=f"✓  {ok_msg}", anchor="nw", fill=t.success, font=(t.font_family, 9))
                y += 22
            else:
                y += 6

        # Privacy InfoBar (margin-top 18px)
        y += 12
        info_h = 56
        draw_rounded_rect(c, x1, y, x2, y + info_h, t.radius_mode_group, fill=t.infobar_bg, outline=t.infobar_border, width=1)
        # Warning triangle icon
        ix, iy = x1 + 20, y + info_h / 2.0
        c.create_polygon(ix, iy - 7, ix - 8, iy + 7, ix + 8, iy + 7, fill=t.infobar_icon, outline="")
        c.create_text(ix, iy + 1, text="!", fill="#FFFFFF", font=(t.font_family, 8, "bold"))
        c.create_text(
            x1 + 38, y + info_h / 2.0,
            text="Privacy: close password managers and other private apps while Freefall is running. Anything visible on screen may be captured during a task.",
            anchor="w", width=cw - 52, fill=t.text_primary, font=(t.font_family, 9),
        )
        y += info_h + 24

        # Footer buttons
        self._reset_box = (x1, y, x1 + 126, y + 34)
        self._allow_box = (x2 - 178, y, x2, y + 34)
        draw_secondary_button(c, *self._reset_box, "Reset memory", state=self._btn_state["reset"], t=t)
        draw_primary_button(c, *self._allow_box, "Allow & start Freefall", state=self._btn_state["allow"], t=t)

        self._content_h = y + 48
        self._redraw_field_borders()

    def _hit(self, box: tuple[float, float, float, float], x: float, y: float) -> bool:
        return box[0] <= x <= box[2] and box[1] <= y <= box[3]

    def _set_hovered_cap(self, key: Optional[str]) -> None:
        if key != self._hovered_cap:
            self._hovered_cap = key
            self._draw_titlebar()

    def _on_title_motion(self, event: tk.Event) -> None:
        hit = None
        for k, b in self._cap_boxes.items():
            if self._hit(b, event.x, event.y):
                hit = k
                break
        self._set_hovered_cap(hit)

    def _on_title_press(self, event: tk.Event) -> None:
        for k, b in self._cap_boxes.items():
            if self._hit(b, event.x, event.y):
                if k == "close":
                    self._allow_and_close()
                elif k == "min":
                    self.win.overrideredirect(False)
                    self.win.iconify()
                elif k == "max":
                    self._maximized = not self._maximized
                    if self._maximized:
                        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
                        self.win.geometry(f"{self.WIDTH}x{min(self._content_h + 34, sh - 20)}+{(sw - self.WIDTH) // 2}+10")
                    else:
                        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
                        wh = min(self._content_h + 34, sh - 60)
                        self.win.geometry(f"{self.WIDTH}x{wh}+{(sw - self.WIDTH) // 2}+{(sh - wh) // 2}")
                return
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _on_title_drag(self, event: tk.Event) -> None:
        self.win.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _on_mousewheel(self, event: tk.Event) -> None:
        try:
            if self.win.winfo_exists():
                self.body_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        except tk.TclError:
            pass

    def _on_body_motion(self, event: tk.Event) -> None:
        x, y = self.body_canvas.canvasx(event.x), self.body_canvas.canvasy(event.y)
        tog = None
        for k, b in self._toggle_boxes.items():
            if self._hit(b, x, y):
                tog = k
                break
        if tog != self._hovered_toggle:
            self._hovered_toggle = tog
            self._draw_body()

        new_r = "hover" if self._hit(self._reset_box, x, y) else "normal"
        new_a = "hover" if self._hit(self._allow_box, x, y) else "normal"
        if new_r != self._btn_state["reset"] or new_a != self._btn_state["allow"]:
            self._btn_state["reset"], self._btn_state["allow"] = new_r, new_a
            self._draw_body()
        self.body_canvas.configure(cursor="hand2" if (tog or new_r == "hover" or new_a == "hover") else "")

    def _on_body_press(self, event: tk.Event) -> None:
        x, y = self.body_canvas.canvasx(event.x), self.body_canvas.canvasy(event.y)
        mapping = {"screen": self.screen_var, "input": self.input_var, "mic": self.mic_var}
        for k, b in self._toggle_boxes.items():
            if self._hit(b, x, y):
                mapping[k].set(not mapping[k].get())
                self._draw_body()
                return
        if self._hit(self._reset_box, x, y):
            self._btn_state["reset"] = "pressed"
            self._draw_body()
            return
        if self._hit(self._allow_box, x, y):
            self._btn_state["allow"] = "pressed"
            self._draw_body()
            return

    def _on_body_release(self, event: tk.Event) -> None:
        x, y = self.body_canvas.canvasx(event.x), self.body_canvas.canvasy(event.y)
        if self._btn_state["reset"] == "pressed":
            self._btn_state["reset"] = "normal"
            self._draw_body()
            if self._hit(self._reset_box, x, y):
                self._reset_memory()
        if self._btn_state["allow"] == "pressed":
            self._btn_state["allow"] = "normal"
            self._draw_body()
            if self._hit(self._allow_box, x, y):
                self._allow_and_close()

    def _reset_memory(self) -> None:
        rows, logs = reset_freefall_memory(runs_dir=RUNS_DIR)
        self.settings["tasks_count"] = 0
        messagebox.showinfo(
            "Freefall Memory Reset",
            f"Cleared {rows} saved task/history records and {logs} session logs.",
            parent=self.win,
        )

    def _allow_and_close(self) -> None:
        entered_key = "" if self._or_ph["is_ph"] else self.key_entry.get().strip()
        if entered_key:
            save_openrouter_key(entered_key)
        entered_openai = "" if self._oa_ph["is_ph"] else self.openai_key_entry.get().strip()
        if entered_openai:
            save_env_key("OPENAI_API_KEY", entered_openai)
        entered_deepseek = "" if self._ds_ph["is_ph"] else self.deepseek_key_entry.get().strip()
        if entered_deepseek:
            save_env_key("DEEPSEEK_API_KEY", entered_deepseek)
        custom_val = "" if self._custom_is_ph else self.custom_text.get("1.0", tk.END).strip()
        prov_val = "" if self._prov_ph["is_ph"] else self.provider_entry.get().strip()
        self.settings.update({
            "permissions_granted": True,
            "default_browser": self.browser_var.get() or "chrome",
            "action_speed": self.action_speed_var.get() or "fast",
            "screen_access": bool(self.screen_var.get()),
            "input_access": bool(self.input_var.get()),
            "mic_access": bool(self.mic_var.get()),
            "provider": prov_val or "auto",
            "custom_instructions": custom_val,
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


def should_use_durable_engine(task: str) -> bool:
    """Route local coding/Q&A/file tasks to DurableAgentRunner and on-screen UI/browser coding to vision."""
    low = task.lower()
    ui_terms = ("open chrome", "chrome profile", "youtube", "gmail", "click ", "screenshot")
    if any(t in low for t in ui_terms):
        return False
    if is_on_screen_coding_task(task):
        return False
    intent = analyze_intent(task)
    return intent.primary_domain in {
        "coding",
        "fullstack",
        "website",
        "data",
        "filesystem",
        "research",
        "hybrid_parallel",
    }


class FreefallHUD:
    """Native Windows 11 Fluent main bar controlling Freefall."""

    WIDTH = 600
    BASE_HEIGHT = 178
    PAD_X = 16
    PLACEHOLDER = "Type a task, or press Ctrl+D to speak"

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Freefall")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)

        self.settings = load_settings()
        self.t = TOKENS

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
        self.unhealthy_specs: set[str] = set()
        self._candidate_models: list[tuple[str, str]] = []
        self._active_pair: tuple[str, str] = (DEFAULT_PROVIDER, "local")
        self._enriched_task: str = ""
        self._active_mode: str = "live"
        self._user_stopped: bool = False

        # Visual state (no blur, no sliding animations, hover/pressed only)
        self._status_text = "Ready"
        self._status_state = "ready"  # ready | busy | mic | error
        self._reply_text = ""
        self._has_placeholder = True
        self._entry_focused = False
        self._run_state = "normal"  # normal | hover | pressed
        self._hovered_id: Optional[str] = None
        self._pulse_phase: float = 0.0

        self.overlay = AnnotationOverlay(root)
        self.voice = WindowsVoiceListener(
            on_phrase=lambda text: self.events.put({"kind": "voice_phrase", "text": text}),
            on_error=lambda err: self.events.put({"kind": "error", "text": err}),
        )
        self._build_ui()
        apply_windows_rounded_corners(self.root)
        self._position_top_center()
        exclude_from_capture(self.root)
        self._poll_events()
        self._start_global_hotkey()

        self.root.bind_all("<Control-d>", lambda _e: self._toggle_voice())
        self.root.bind_all("<Control-D>", lambda _e: self._toggle_voice())

        if not self.settings.get("permissions_granted") or not load_openrouter_key():
            self.root.after(150, self._open_permissions)

    def _build_ui(self) -> None:
        t = self.t
        self.root.configure(bg=t.bar_bg)
        self.canvas = tk.Canvas(
            self.root,
            width=self.WIDTH,
            height=self.BASE_HEIGHT,
            bg=t.bar_bg,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        self.entry = tk.Entry(
            self.canvas,
            bg=t.card_bg,
            fg=t.text_placeholder,
            insertbackground=t.text_primary,
            relief="flat",
            bd=0,
            font=(t.font_family, 10),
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
        self.canvas.bind("<Leave>", lambda _e: self._set_hovered(None))

        self.reply_box = tk.Text(
            self.canvas,
            bg=t.card_bg,
            fg=t.text_primary,
            insertbackground=t.text_primary,
            relief="flat",
            bd=0,
            highlightthickness=0,
            wrap="word",
            font=(t.font_family, 9),
            padx=4,
            pady=2,
            cursor="xterm",
        )
        self.reply_box.bind("<Key>", self._on_reply_key)
        self.reply_scroll = tk.Scrollbar(
            self.canvas,
            orient="vertical",
            command=self.reply_box.yview,
            width=10,
        )
        self.reply_box.configure(yscrollcommand=self.reply_scroll.set)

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
            self.entry.configure(fg=self.t.text_placeholder)
        else:
            self._has_placeholder = False
            self.entry.configure(fg=self.t.text_primary)
        self._draw_input_row()

    def _on_entry_focus_in(self, _e: Optional[tk.Event] = None) -> None:
        self._entry_focused = True
        if self._has_placeholder:
            self._has_placeholder = False
            self.entry.delete(0, tk.END)
            self.entry.configure(fg=self.t.text_primary)
        self._draw_input_row()

    def _on_entry_focus_out(self, _e: Optional[tk.Event] = None) -> None:
        self._entry_focused = False
        if not self.entry.get().strip():
            self._has_placeholder = True
            self.entry.delete(0, tk.END)
            self.entry.insert(0, self.PLACEHOLDER)
            self.entry.configure(fg=self.t.text_placeholder)
        self._draw_input_row()

    def _redraw_all(self) -> None:
        t = self.t
        w = self.WIDTH
        reply_h = self._reply_height()
        h = self.BASE_HEIGHT + reply_h
        self.canvas.configure(width=w, height=h, bg=t.bar_bg)
        self.canvas.delete("all")

        # Window surface + 1px border
        draw_rounded_rect(
            self.canvas, 0, 0, w - 1, h - 1, t.radius_window,
            fill=t.bar_bg, outline=t.border_window, width=1,
        )

        self._draw_header()
        self._draw_mode_group()
        self._draw_input_row()
        self._draw_footer()
        self._draw_reply()

        self.entry.configure(bg=t.card_bg, insertbackground=t.text_primary)
        self.entry.configure(fg=t.text_placeholder if self._has_placeholder else t.text_primary)
        self.canvas.create_window(
            self.PAD_X + 42, 118,
            width=w - (self.PAD_X * 2) - 130,
            height=24,
            anchor="w",
            window=self.entry,
        )
        self.root.geometry(f"{w}x{h}")

    def _draw_header(self) -> None:
        t = self.t
        self.canvas.delete("header")
        y_mid = 25
        x = self.PAD_X

        # 22px App Icon + "Freefall" 14px bold
        draw_app_icon(self.canvas, x, y_mid - 11, 22, t=t, tags="header")
        self.canvas.create_text(
            x + 30, y_mid, text="Freefall", anchor="w",
            fill=t.text_primary, font=(t.font_family, 11, "bold"), tags="header",
        )

        # Status: 8px dot + 12.5px secondary text
        if self._status_state == "busy":
            dot = t.busy
        elif self._status_state in ("mic", "error"):
            dot = t.danger
        else:
            dot = t.success

        dot_cx = x + 98
        self.canvas.create_oval(
            dot_cx - 4, y_mid - 4, dot_cx + 4, y_mid + 4,
            fill=dot, outline="", tags="header",
        )
        self.canvas.create_text(
            dot_cx + 10, y_mid, text=self._status_text, anchor="w",
            fill=t.text_secondary, font=(t.font_family, 9), tags="header",
        )

        # Right ghost buttons: settings, minimize, close
        rx = self.WIDTH - self.PAD_X
        self._icon_boxes: dict[str, tuple[int, int, int, int]] = {}
        for key, glyph in (("close", "×"), ("min", "–"), ("gear", "⚙")):
            x1, y1, x2, y2 = rx - 28, y_mid - 14, rx, y_mid + 14
            self._icon_boxes[key] = (x1, y1, x2, y2)
            draw_ghost_icon(
                self.canvas, x1, y1, x2, y2, glyph,
                hovered=(self._hovered_id == key),
                is_close=(key == "close"),
                t=t, tags="header",
            )
            rx -= 30

    def _draw_mode_group(self) -> None:
        t = self.t
        self.canvas.delete("mode_group")
        x1, y1 = self.PAD_X, 50
        x2, y2 = self.WIDTH - self.PAD_X, 83
        draw_rounded_rect(
            self.canvas, x1, y1, x2, y2, t.radius_mode_group,
            fill=t.card_bg, outline=t.border_control, width=1, tags="mode_group",
        )

        seg_w = (x2 - x1) / 3.0
        current = self.mode.get()
        self._mode_boxes: dict[str, tuple[float, float, float, float]] = {}

        for idx, (value, label) in enumerate((("live", "Act"), ("dry-run", "Dry-run"), ("guide", "Guide"))):
            sx1 = x1 + idx * seg_w
            sx2 = sx1 + seg_w
            self._mode_boxes[value] = (sx1, y1, sx2, y2)
            active = current == value
            hovered = self._hovered_id == f"mode:{value}"

            if active:
                fill = t.accent_hover if hovered else t.accent
                # Crisp inset fill respecting outer 6px corners
                pad_l = 1 if idx == 0 else 0
                pad_r = 1 if idx == 2 else 0
                r = t.radius_mode_group - 1 if idx in (0, 2) else 0
                draw_rounded_rect(
                    self.canvas, sx1 + pad_l, y1 + 1, sx2 - pad_r, y2 - 1, r,
                    fill=fill, outline="", tags="mode_group",
                )
                fg, weight = "#FFFFFF", "bold"
            else:
                if hovered:
                    r = t.radius_mode_group - 1 if idx in (0, 2) else 0
                    draw_rounded_rect(
                        self.canvas, sx1 + 1, y1 + 1, sx2 - 1, y2 - 1, r,
                        fill=t.secondary_hover, outline="", tags="mode_group",
                    )
                fg, weight = t.text_primary, "normal"

            self.canvas.create_text(
                (sx1 + sx2) / 2.0, (y1 + y2) / 2.0,
                text=label, fill=fg, font=(t.font_family, 10, weight), tags="mode_group",
            )

            if idx < 2:
                self.canvas.create_line(
                    sx2, y1 + 1, sx2, y2 - 1, fill=t.mode_divider, width=1, tags="mode_group",
                )

    def _draw_input_row(self) -> None:
        t = self.t
        self.canvas.delete("input_row")
        x1, y1 = self.PAD_X, 95
        x2, y2 = self.WIDTH - self.PAD_X, 141
        draw_text_field(self.canvas, x1, y1, x2, y2, focused=self._entry_focused, t=t, tags="input_row")

        # Left 32x32 ghost mic button
        mx1, my1, mx2, my2 = x1 + 6, y1 + 7, x1 + 38, y1 + 39
        self._mic_box = (mx1, my1, mx2, my2)
        if self.voice.listening:
            draw_rounded_rect(self.canvas, mx1, my1, mx2, my2, t.radius_control, fill=t.danger, outline="", tags="input_row")
            mic_fg = "#FFFFFF"
        else:
            if self._hovered_id == "mic":
                draw_rounded_rect(self.canvas, mx1, my1, mx2, my2, t.radius_control, fill=t.ghost_hover, outline="", tags="input_row")
            mic_fg = t.text_secondary
        mcx, mcy = (mx1 + mx2) / 2.0, (my1 + my2) / 2.0
        draw_rounded_rect(self.canvas, mcx - 3, mcy - 7, mcx + 3, mcy + 2, 3, fill="", outline=mic_fg, width=1.5, tags="input_row")
        self.canvas.create_arc(mcx - 5.5, mcy - 3, mcx + 5.5, mcy + 5, start=180, extent=180, style="arc", outline=mic_fg, width=1.5, tags="input_row")
        self.canvas.create_line(mcx, mcy + 5, mcx, mcy + 8.5, fill=mic_fg, width=1.5, tags="input_row")
        self.canvas.create_line(mcx - 3, mcy + 8.5, mcx + 3, mcy + 8.5, fill=mic_fg, width=1.5, tags="input_row")

        # Right Run / Stop primary button inside field
        bx2 = x2 - 6
        bx1 = bx2 - 76
        by1 = y1 + 6
        by2 = y2 - 6
        self._run_box = (bx1, by1, bx2, by2)

        if self.running:
            draw_primary_button(self.canvas, bx1, by1, bx2, by2, "Stop", state=self._run_state, t=t, tags="input_row")
        elif self._has_user_text():
            draw_primary_button(self.canvas, bx1, by1, bx2, by2, "Run", state=self._run_state, t=t, tags="input_row")
        else:
            draw_primary_button(self.canvas, bx1, by1, bx2, by2, "Run", state="disabled", t=t, tags="input_row")

    def _draw_footer(self) -> None:
        t = self.t
        self.canvas.delete("footer")
        y_mid = 161

        # Plain 12px secondary text (no key chips)
        self.canvas.create_text(
            self.PAD_X, y_mid,
            text="Ctrl+Alt+F summon · Ctrl+D voice · Esc×2 stop",
            anchor="w", fill=t.text_secondary, font=(t.font_family, 9), tags="footer",
        )

        rx = self.WIDTH - self.PAD_X
        safe_on = bool(self.safe_checks.get())
        safe_txt = "Safe: On" if safe_on else "Safe: Off"
        sw = 70
        self._safe_box = (rx - sw, y_mid - 12, rx, y_mid + 12)
        draw_small_toggle(
            self.canvas, rx - sw, y_mid - 12, rx, y_mid + 12,
            safe_txt, active=safe_on, hovered=(self._hovered_id == "safe"), t=t, tags="footer",
        )
        rx -= sw + 6

        fast_on = self.speed_mode.get() == "fastest"
        fast_txt = "Fastest" if fast_on else "Normal"
        fw = 64
        self._speed_box = (rx - fw, y_mid - 12, rx, y_mid + 12)
        draw_small_toggle(
            self.canvas, rx - fw, y_mid - 12, rx, y_mid + 12,
            fast_txt, active=fast_on, hovered=(self._hovered_id == "speed"), t=t, tags="footer",
        )
        rx -= fw + 10

        count = int(self.settings.get("tasks_count", 0))
        self.canvas.create_text(
            rx, y_mid, text=f"Tasks: {count}", anchor="e",
            fill=t.text_secondary, font=(t.font_family, 9), tags="footer",
        )

    def _on_reply_key(self, event: tk.Event) -> Optional[str]:
        ctrl = bool(event.state & 0x4)
        if ctrl and event.keysym.lower() in ("c", "a"):
            return None
        if event.keysym in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next"):
            return None
        return "break"

    def _reply_height(self) -> int:
        if not self._reply_text:
            return 0
        visual_lines = 0
        for raw_line in self._reply_text.splitlines() or [""]:
            visual_lines += max(1, (len(raw_line) // 72) + 1)
        return min(260, 14 + visual_lines * 16) + 8

    def _draw_reply(self) -> None:
        self.canvas.delete("reply")
        rh = self._reply_height()
        if rh <= 0:
            self.reply_box.delete("1.0", tk.END)
            return
        t = self.t
        x1, y1 = self.PAD_X, self.BASE_HEIGHT - 2
        x2, y2 = self.WIDTH - self.PAD_X, self.BASE_HEIGHT + rh - 8
        draw_rounded_rect(self.canvas, x1, y1, x2, y2, t.radius_control, fill=t.card_bg, outline=t.border_card, width=1, tags="reply")
        cur_txt = self.reply_box.get("1.0", "end-1c")
        if cur_txt != self._reply_text:
            self.reply_box.delete("1.0", tk.END)
            self.reply_box.insert("1.0", self._reply_text)
        self.reply_box.configure(bg=t.card_bg, fg=t.text_primary)
        box_w = (x2 - x1) - 24
        box_h = max(20, (y2 - y1) - 8)
        self.canvas.create_window(
            x1 + 8, y1 + 4,
            width=box_w,
            height=box_h,
            anchor="nw",
            window=self.reply_box,
            tags="reply",
        )
        self.canvas.create_window(
            x2 - 14, y1 + 4,
            width=10,
            height=box_h,
            anchor="nw",
            window=self.reply_scroll,
            tags="reply",
        )

    def _hit(self, box: tuple[float, float, float, float], x: float, y: float) -> bool:
        return box[0] <= x <= box[2] and box[1] <= y <= box[3]

    def _set_hovered(self, hit_id: Optional[str]) -> None:
        if hit_id == self._hovered_id:
            return
        self._hovered_id = hit_id
        self._run_state = "hover" if hit_id == "run" else "normal"
        self._draw_header()
        self._draw_mode_group()
        self._draw_input_row()
        self._draw_footer()
        self.canvas.configure(cursor="hand2" if hit_id else "")

    def _on_canvas_motion(self, event: tk.Event) -> None:
        x, y = event.x, event.y
        hit: Optional[str] = None
        for key, box in self._icon_boxes.items():
            if self._hit(box, x, y):
                hit = key
                break
        if hit is None:
            for mval, box in self._mode_boxes.items():
                if self._hit(box, x, y):
                    hit = f"mode:{mval}"
                    break
        if hit is None and self._hit(self._mic_box, x, y):
            hit = "mic"
        if hit is None and self._hit(self._run_box, x, y) and (self.running or self._has_user_text()):
            hit = "run"
        if hit is None and self._hit(self._speed_box, x, y):
            hit = "speed"
        if hit is None and self._hit(self._safe_box, x, y):
            hit = "safe"
        self._set_hovered(hit)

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
        if self._hit(self._run_box, x, y) and (self.running or self._has_user_text()):
            self._run_state = "pressed"
            self._draw_input_row()
            return
        if self._hit(self._speed_box, x, y):
            self._toggle_speed()
            return
        if self._hit(self._safe_box, x, y):
            self._toggle_safe()
            return
        if y < 48:
            self._start_drag(event)

    def _on_canvas_release(self, event: tk.Event) -> None:
        if self._run_state == "pressed":
            self._run_state = "hover" if self._hit(self._run_box, event.x, event.y) else "normal"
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
        if event.y < 48:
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
            apply_windows_rounded_corners(self.root)
            exclude_from_capture(self.root)

    def _quit(self) -> None:
        self._hotkey_stop.set()
        self.voice.stop()
        self._stop_task()
        self.overlay.clear()
        self.root.destroy()

    def _set_mode(self, mode: str) -> None:
        self.mode.set(mode)
        self._draw_mode_group()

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
            self._set_status("Ready")
            self._draw_input_row()
            return
        if not self.settings.get("mic_access", True):
            self._show_reply("Microphone permission is disabled. Enable it in Settings.")
            return
        if self.voice.start():
            self._set_status("Listening…")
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
        if not new_settings.get("input_access", True):
            self._set_mode("dry-run")
        self._refresh_footer_hint()
        if load_openrouter_key() or load_deepseek_key() or load_openai_key():
            self._set_status("Ready")
            self._show_reply(
                f"Setup complete · Default browser: {new_settings.get('default_browser', 'chrome').title()}"
            )
        else:
            self._set_status("No API key")
            self._show_reply("No API key configured. Open Settings to add one.")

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
            if getattr(self, "_active_durable_tasks", None) and self.proc is None and should_use_durable_engine(task):
                low = task.lower()
                is_steer = low.startswith(("actually", "instead", "also ", "wait,", "stop and", "fix that"))
                if not is_steer:
                    self._clear_entry()
                    self._start_durable_engine_task(task)
                    return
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

        if mode == "live" and task.strip().lower() in {"resume", "resume task", "continue last task"}:
            resumable = TaskStateStore().list_resumable(user_id="local")
            if not resumable:
                self._set_status("Ready")
                self._show_reply("No paused or incomplete tasks available to resume.")
                return
            st = resumable[0]
            self._start_durable_engine_task(st.objective, resume_task_id=st.task_id)
            return

        if self._should_use_durable_engine(task) and mode == "live":
            self._start_durable_engine_task(task)
            return

        self.overlay.clear()
        clear_stale_tasks()
        self.current_task = task
        self._user_stopped = False

        preferred_provider = str(self.settings.get("provider", "auto") or "auto")
        self._candidate_models = [
            (p, d)
            for (p, d) in select_models_for_task(
                task,
                has_openrouter=bool(api_key),
                has_deepseek=bool(deepseek_key),
                has_openai=bool(openai_key),
                preferred_provider=preferred_provider,
                unhealthy_vendors=self.unhealthy_vendors,
                safe_checks=bool(self.safe_checks.get()),
            )
            if p not in getattr(self, "unhealthy_specs", set())
        ]
        if not self._candidate_models:
            self.unhealthy_vendors.clear()
            self.unhealthy_specs.clear()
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
        env = build_child_env()
        openrouter_key = load_openrouter_key()
        openai_key = load_openai_key()
        deepseek_key = load_deepseek_key()
        if openrouter_key:
            env["OPENROUTER_API_KEY"] = openrouter_key
        if openai_key:
            env["OPENAI_API_KEY"] = openai_key
        if deepseek_key:
            env["DEEPSEEK_API_KEY"] = deepseek_key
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

    def _should_use_durable_engine(self, task: str) -> bool:
        return should_use_durable_engine(task)

    def _start_durable_engine_task(self, task: str, resume_task_id: str | None = None) -> None:
        self.overlay.clear()
        self.current_task = task
        self._user_stopped = False
        self.running = True
        self.start_t = time.monotonic()
        self.last_error = ""
        self._draw_input_row()
        self._set_status(self._running_status_text(), AMBER)

        if not hasattr(self, "_task_manager"):
            self._task_manager = TaskManager(max_workers=4)
        if not hasattr(self, "_active_durable_tasks"):
            self._active_durable_tasks = {}

        workspace = resolve_task_workspace(task, install_repo_dir=REPO_DIR)
        openrouter_key = load_openrouter_key()
        deepseek_key = load_deepseek_key()
        openai_key = load_openai_key()
        if openrouter_key:
            os.environ["OPENROUTER_API_KEY"] = openrouter_key
        if deepseek_key:
            os.environ["DEEPSEEK_API_KEY"] = deepseek_key
        if openai_key:
            os.environ["OPENAI_API_KEY"] = openai_key

        policy = PermissionPolicy(
            user_id="local",
            workspace_root=workspace,
            allow_fs_read=True,
            allow_fs_write=bool(self.settings.get("input_access", True)),
            allow_terminal=bool(self.settings.get("input_access", True)),
            allow_git=True,
            allow_desktop=bool(self.settings.get("input_access", True)),
            allow_browser=bool(self.settings.get("input_access", True)),
            confirm_irreversible=bool(self.safe_checks.get()),
        )
        pref_model = str(self.settings.get("provider", "auto") or "auto")
        runner = DurableAgentRunner(
            policy=policy,
            preferred_model=pref_model,
            desktop_lease=self._task_manager.desktop_lease,
        )
        job_id = f"job_{int(time.monotonic() * 1000)}_{len(self._active_durable_tasks) + 1}"
        job_rec: dict[str, Any] = {
            "runner": runner,
            "task_id": resume_task_id,
            "objective": task,
            "cancelled": False,
        }
        self._active_durable_tasks[job_id] = job_rec
        self._active_engine_runner = runner
        self._active_engine_task_id = resume_task_id

        n_active = len(self._active_durable_tasks)
        prefix = f"Task #{n_active} " if n_active > 1 else ""
        self._show_reply(f"{prefix}{'Resuming' if resume_task_id else 'Planning & executing'}: {task}")

        def _on_progress(kind: str, data: dict) -> None:
            if kind == "planned":
                tid = data.get("task_id")
                job_rec["task_id"] = tid
                if self._active_engine_runner is runner:
                    self._active_engine_task_id = tid
                self.events.put({"kind": "plan", "text": f"Planned {data.get('subtasks', 0)} steps in {workspace}"})
            elif kind == "status":
                self.events.put({"kind": "phase", "phase": str(data.get("phase", ""))})
            elif kind == "model_call":
                self.events.put({"kind": "thought", "text": f"AI reasoning turn {data.get('turn', 1)} ({data.get('workload', 'coding')})…"})
            elif kind == "subtask_start":
                self.events.put({"kind": "thought", "text": f"Running: {data.get('title', '')}"})

        def _run_job() -> None:
            try:
                if resume_task_id:
                    outcome = runner.resume(resume_task_id, on_progress=_on_progress)
                else:
                    outcome = runner.run(task, on_progress=_on_progress)
                if job_rec["cancelled"] or self._user_stopped or outcome.status == "cancelled":
                    self.events.put({"kind": "cancelled"})
                    self.events.put({"kind": "exit", "code": 1, "job_id": job_id})
                elif outcome.verified:
                    answer_text = (outcome.answer or "").strip()
                    if answer_text:
                        self.events.put({"kind": "result", "text": outcome.answer})
                        self.events.put({"kind": "exit", "code": 0, "job_id": job_id})
                    else:
                        self.events.put({"kind": "error", "text": "Task completed without returning a user-facing answer."})
                        self.events.put({"kind": "exit", "code": 1, "job_id": job_id})
                elif outcome.status == "incomplete":
                    rem = ", ".join(outcome.pending_subtasks or outcome.unmet_criteria)
                    msg = outcome.termination_explanation or outcome.summary or f"Incomplete (remaining: {rem})"
                    self.events.put({"kind": "incomplete", "text": msg})
                    self.events.put({"kind": "exit", "code": 1, "job_id": job_id})
                else:
                    self.events.put({"kind": "error", "text": outcome.summary or "Task failed."})
                    self.events.put({"kind": "exit", "code": 1, "job_id": job_id})
            except Exception as exc:
                if job_rec["cancelled"] or self._user_stopped:
                    self.events.put({"kind": "cancelled"})
                else:
                    self.events.put({"kind": "error", "text": f"Engine error: {exc}"})
                self.events.put({"kind": "exit", "code": 1, "job_id": job_id})
            finally:
                self._active_durable_tasks.pop(job_id, None)
                if self._active_engine_runner is runner:
                    self._active_engine_runner = None
                    self._active_engine_task_id = None

        job_rec["future"] = self._task_manager._pool.submit(_run_job)

    def _stop_task(self) -> None:
        self._user_stopped = True
        self._candidate_models.clear()
        self.last_error = ""
        for rec in list(getattr(self, "_active_durable_tasks", {}).values()):
            rec["cancelled"] = True
            r = rec.get("runner")
            tid = rec.get("task_id")
            if r is not None and tid:
                try:
                    r.cancel(tid)
                except Exception:
                    pass
        engine_runner = getattr(self, "_active_engine_runner", None)
        engine_task_id = getattr(self, "_active_engine_task_id", None)
        if engine_runner is not None and engine_task_id:
            try:
                engine_runner.cancel(engine_task_id)
            except Exception:
                pass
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
        self._show_reply("")
        self._set_status("Ready")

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
        elif kind in ("plan", "thought"):
            msg = str(ev.get("text") or "").strip()
            if msg:
                self._show_reply(msg)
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
            self.entry.configure(fg=self.t.text_primary)
            self._draw_input_row()
            if phrase.lower() in {"stop", "stop freefall", "cancel"}:
                self._pending_restart_task = None
                self._stop_task()
            elif self.running:
                self._pending_restart_task = f"Original goal: {self.current_task} | Voice update: {phrase}"
                self._stop_task()
            else:
                self._start_task(phrase)
        elif kind == "phase":
            phase = ev.get("phase", "")
            label = {
                "planning": "Planning…",
                "running": "Running…",
                "verifying": "Verifying…",
                "repairing": "Repairing…",
            }.get(phase)
            if label:
                self._set_status(label, AMBER)
        elif kind == "incomplete":
            self.last_error = ev["text"]
            self._show_reply(ev["text"])
            self._set_status("Incomplete", AMBER)
        elif kind == "cancelled":
            self.last_error = ""
            self._show_reply("")
            self._set_status("Ready")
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
                failed_spec = self._active_pair[0]
                failed_provider = failed_spec.split(":", 1)[0].lower()
                if any(tok in err_l for tok in ("402", "insufficient balance", "no credits", "can only afford", "429", "502", "503", "504", "timeout", "timed out", "providererror", "404", "400")):
                    if failed_provider == "openrouter":
                        self.unhealthy_specs.add(failed_spec)
                        if "402" in err_l or "can only afford" in err_l or "no credits" in err_l:
                            # Paid OpenRouter credits exhausted: drop other paid OpenRouter specs, keep :free models
                            self._candidate_models = [
                                (p, d) for (p, d) in self._candidate_models
                                if p not in self.unhealthy_specs
                                and (p.split(":", 1)[0].lower() != "openrouter" or p.endswith(":free") or p == "openrouter:openrouter/free")
                            ]
                            # Also switch structured paid decider to free/local decider if paid OpenRouter failed
                            self._candidate_models = [
                                (p, "local" if (d.startswith("structured:openrouter:") and not d.endswith(":free")) else d)
                                for (p, d) in self._candidate_models
                            ]
                        else:
                            self._candidate_models = [
                                (p, d) for (p, d) in self._candidate_models
                                if p != failed_spec
                            ]
                    else:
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
            still_active = len(getattr(self, "_active_durable_tasks", {}))
            if still_active > 0 and not self._user_stopped:
                self.running = True
                self._draw_input_row()
                self._set_status(f"Running ({still_active} tasks)…", AMBER)
                return
            self.running = False
            self._draw_input_row()
            if code == 0 and not self._user_stopped:
                self._clear_entry()
                self._set_status("Ready")
            elif self._user_stopped:
                self._show_reply("")
                self._set_status("Ready")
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
