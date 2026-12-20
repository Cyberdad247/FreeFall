"""Unit tests for the Windows Skydive-style HUD parser and scaler."""

from __future__ import annotations

import importlib.util
from pathlib import Path

HUD_PATH = Path(__file__).resolve().parents[1] / "freefall_hud.py"
SPEC = importlib.util.spec_from_file_location("freefall_hud", HUD_PATH)
assert SPEC is not None and SPEC.loader is not None
hud = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hud)


def test_parse_frame_line() -> None:
    ev = hud.parse_stream_line(
        "[  0.297] turn 1: frame #1 age 250 ms, 1280x720, 80 KB -> openrouter:google/gemini-3.1-flash-lite"
    )
    assert ev == {"kind": "frame", "frame_w": 1280, "frame_h": 720}


def test_parse_box_command_overlay() -> None:
    ev = hud.parse_stream_line('[  2.375] cmd 1.1  box 0 684 1280 36 "taskbar"')
    assert ev is not None
    assert ev["kind"] == "cmd"
    assert ev["overlay"] == {
        "shape": "box",
        "x": 0,
        "y": 684,
        "w": 1280,
        "h": 36,
        "label": "taskbar",
    }


def test_parse_point_command_overlay() -> None:
    ev = hud.parse_stream_line("[  1.200] cmd 1.2  click 640 360")
    assert ev is not None
    assert ev["overlay"] == {"shape": "point", "x": 640, "y": 360}


def test_parse_circle_command_overlay() -> None:
    ev = hud.parse_stream_line("[  1.200] cmd 1.2  circle 500 300 40")
    assert ev is not None
    assert ev["overlay"] == {"shape": "circle", "x": 500, "y": 300, "r": 40}


def test_parse_answer_and_result() -> None:
    ans = hud.parse_stream_line('[  2.610] cmd 1.2  answer "Taskbar is at the bottom."')
    assert ans is not None and ans["text"] == "Taskbar is at the bottom."

    res = hud.parse_stream_line(
        "[  2.750] result: done after 1 turn(s), 3 command(s): described screen"
    )
    assert res == {
        "kind": "result",
        "text": "done after 1 turn(s), 3 command(s): described screen",
    }


def test_scale_rect_720p_to_1080p() -> None:
    x1, y1, x2, y2 = hud.scale_rect(0, 684, 1280, 36, 1280, 720, 1920, 1080)
    assert (x1, y1, x2, y2) == (0, 1026, 1920, 1080)


def test_parse_error_line() -> None:
    ev = hud.parse_stream_line("aborted: no terminal to type the confirmation in")
    assert ev == {"kind": "error", "text": "aborted: no terminal to type the confirmation in"}


def test_mouse_move_deadzone() -> None:
    from freefall.act.interrupt_win import should_report_mouse_move

    assert should_report_mouse_move(None, 100, 100) is False
    assert should_report_mouse_move((100, 100), 115, 110) is False  # jitter ignored
    assert should_report_mouse_move((100, 100), 145, 100) is True  # deliberate move triggers


def test_scale_point_frame_pixels_and_grid() -> None:
    # Default: frame pixels (1280x720 -> 1920x1080)
    assert hud.scale_point(640, 360, 1280, 720, 1920, 1080) == (960, 540)
    # Explicit 0-1000 normalized grid
    assert hud.scale_point(500, 500, 1280, 720, 1920, 1080, normalized_grid=True) == (960, 540)
    assert hud.scale_point(75, 605, 1280, 720, 1920, 1080, normalized_grid=True) == (144, 653)


def test_build_run_command_fastest_and_safe_toggles() -> None:
    fast = hud.build_run_command("build sheet", mode="live", speed_mode="fastest", safe_checks=False)
    assert "--fps" in fast and fast[fast.index("--fps") + 1] == "6"
    assert "--max-turns" in fast and fast[fast.index("--max-turns") + 1] == "25"
    assert "--no-confirm" in fast
    assert "--live" in fast and "--yes-live" in fast

    safe = hud.build_run_command("send email", mode="live", speed_mode="normal", safe_checks=True)
    assert safe[safe.index("--fps") + 1] == "4"
    assert "--no-confirm" not in safe

    dry = hud.build_run_command("inspect", mode="dry-run", speed_mode="fastest", safe_checks=False)
    assert "--dry-run" in dry and "--live" not in dry


def test_parse_arrow_clear_and_confirm() -> None:
    arr = hud.parse_stream_line("[  1.050] cmd 1.1  arrow 100 200 450 550")
    assert arr is not None
    assert arr["overlay"] == {"shape": "arrow", "x1": 100, "y1": 200, "x2": 450, "y2": 550}

    clr = hud.parse_stream_line("[  1.250] cmd 1.2  clear")
    assert clr is not None
    assert clr["overlay"] == {"shape": "clear"}

    conf = hud.parse_stream_line("[confirm] press return  (risky). Run it? [y/N] ")
    assert conf == {"kind": "confirm", "prompt": "press return  (risky)."}

    err = hud.parse_stream_line("ProviderError: HTTP 402 from api.deepseek.com: Insufficient Balance")
    assert err == {
        "kind": "error",
        "text": "ProviderError: HTTP 402 from api.deepseek.com: Insufficient Balance",
    }

def test_parse_python_exception_line() -> None:
    line = "RuntimeError: provider unavailable"
    assert hud.parse_stream_line(line) == {"kind": "error", "text": line}
    assert hud.parse_stream_line("ordinary output: no error") is None
    for line in ("package.ConnectionError: offline", "Exception: no model", "SystemExit"):
        assert hud.parse_stream_line(line) == {"kind": "error", "text": line}

def test_reader_surfaces_traceback_cause() -> None:
    from io import StringIO
    from queue import Queue
    from types import SimpleNamespace

    reader = hud.FreefallHUD.__new__(hud.FreefallHUD)
    reader.events = Queue()
    stream = "Traceback (most recent call last):\nRuntimeError: provider unavailable\n"
    proc = SimpleNamespace(stdout=StringIO(stream), wait=lambda: 1)
    reader._reader_loop(proc)
    assert reader.events.get_nowait()["text"] == "Traceback (most recent call last):"
    assert reader.events.get_nowait() == {"kind": "error", "text": "RuntimeError: provider unavailable"}
    assert reader.events.get_nowait() == {"kind": "exit", "code": 1}

def test_child_env_unicode_output(monkeypatch) -> None:
    import os
    import subprocess
    import sys

    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    env = hud.build_child_env()
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert os.environ["PYTHONIOENCODING"] == "cp1252"
    proc = subprocess.run([sys.executable, "-c", "print('\\u25cf')"], env=env, capture_output=True)
    assert proc.returncode == 0
    assert proc.stdout.decode("utf-8").strip() == "\u25cf"