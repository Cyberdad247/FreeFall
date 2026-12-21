"""Regression tests for confirmed Freefall bug fixes:
1. Premature 'Task completed' & LocalDecider / same-turn mutating done rejection.
2. Windows clipboard `paste` command & multi-line code preservation.
3. On-screen coding question routing vs local workspace routing + raised max_tokens.
4. Read-only / Q&A coding questions passing verify_requirements cleanly.
"""

from __future__ import annotations

import asyncio
import ctypes
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.act import windows as W
from freefall.act.events import HeldState, plan_events
from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain.loop import BrainConfig
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.decide.local import LocalDecider
from freefall.decide.base import Question
from freefall.engine.coding import CodingEngine
from freefall.engine.planner import analyze_intent, is_on_screen_coding_task
from freefall.engine.security import AuthorizationGuard, PermissionPolicy
from freefall.engine.verifier import verify_requirements
from freefall.win_apps import select_models_for_task

REPO_ROOT = Path(__file__).resolve().parents[1]
HUD_SPEC = importlib.util.spec_from_file_location("freefall_hud_tested", REPO_ROOT / "freefall_hud.py")
assert HUD_SPEC and HUD_SPEC.loader
hud = importlib.util.module_from_spec(HUD_SPEC)
HUD_SPEC.loader.exec_module(hud)


def _live(scripts, **cfg):
    from test_brain import _live as _brain_live, _screen_moves_after_each_action

    brain, provider, backend, decider = _brain_live(scripts, **cfg)
    _screen_moves_after_each_action(brain)
    return brain, provider, backend, decider


# ---------------------------------------------------------------------------
# 1. Premature "Task Completed" & Broken `done` Verification
# ---------------------------------------------------------------------------


def test_same_turn_mutating_action_and_done_is_rejected_until_next_screenshot():
    brain, provider, backend, _ = _live(
        ['click 746 519\ndone "submitted"\n', 'done "confirmed visible"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        early_done_threshold=None,
    )
    result = asyncio.run(brain.run("submit the solution"))
    assert result.status == "done"
    assert result.turns == 2
    assert len(provider.calls) == 2
    assert "Do not write done on the same turn" in provider.calls[1]["messages"][1].content
    assert result.summary == "confirmed visible"


def test_done_threshold_raised_and_local_decider_cannot_rubber_stamp_done():
    assert BrainConfig().done_threshold == pytest.approx(0.7)

    # LocalDecider must return None for step_done, never 0.5
    ans = asyncio.run(LocalDecider().decide([Question("step_done", "predicate", "Is it done?")]))
    assert len(ans) == 1
    assert ans[0].probability is None

    # A remote decider returning 0.6 is below 0.7 threshold and must not falsely succeed
    brain, _, _, _ = _live(
        ['done "maybe"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.6}),
        max_turns=1,
        early_done_threshold=None,
    )
    result = asyncio.run(brain.run("check status"))
    assert result.status == "unverified"
    assert result.verified_p == pytest.approx(0.6)


def test_local_decider_requires_clean_followup_turn_after_mutating_turn():
    # With LocalDecider (no vision), even a non-click mutating verb like `open` + `done`
    # cannot complete on the same turn; only a clean follow-up `done` turn succeeds.
    brain, provider, _, _ = _live(
        ['scroll 200 200 0 200\ndone "scrolled"\n', 'done "verified on next frame"\n'],
        decider=LocalDecider(),
        early_done_threshold=None,
    )
    result = asyncio.run(brain.run("scroll down the page"))
    assert result.status == "done"
    assert result.turns == 2
    assert result.summary == "verified on next frame"


def test_select_models_for_task_preserves_structured_verifier_and_valid_models():
    pairs = select_models_for_task(
        "open chrome and buy shoes",
        has_openrouter=True,
        has_deepseek=True,
        has_openai=True,
        safe_checks=False,
    )
    assert pairs[0][1].startswith("structured:")
    all_specs = {p for p, _ in pairs}
    assert "deepseek:deepseek-flash" not in all_specs
    assert "openai:gpt-6-luna" not in all_specs


# ---------------------------------------------------------------------------
# 2. Code Entry via Clipboard Paste (preserve newlines, indent, braces)
# ---------------------------------------------------------------------------


def test_paste_command_and_multiline_code_preserve_formatting():
    code = "def two_sum(nums, target):\n    seen = {}\n    for i, x in enumerate(nums):\n        if target - x in seen:\n            return [seen[target - x], i]\n        seen[x] = i\n"
    escaped = code.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    cmd = parse_line(f'paste "{escaped}"')
    assert cmd is not None and cmd.verb == "paste"
    assert cmd.args["text"] == code

    evs = plan_events(cmd, None, HeldState())
    assert len(evs) == 1
    assert evs[0].kind == "clipboard_paste"
    assert evs[0].text == code
    assert "\n    seen = {}" in evs[0].text


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows type auto-routes to clipboard_paste")
def test_windows_multiline_type_auto_routes_to_clipboard_paste():
    code = "public class Solution {\n    public int fact(int n) {\n        return n <= 1 ? 1 : n * fact(n - 1);\n    }\n}"
    escaped = code.replace("\n", "\\n")
    cmd = parse_line(f'type "{escaped}"')
    assert cmd is not None and cmd.verb == "type"
    evs = plan_events(cmd, None, HeldState())
    assert [e.kind for e in evs] == ["clipboard_paste"]
    assert evs[0].text == code


def test_windows_backend_paste_text_writes_utf16_and_restores_previous(monkeypatch):
    clipboard_mem: dict[int, str] = {W.CF_UNICODETEXT: "previous clipboard"}
    dispatched: list = []
    allocs: dict[int, bytearray] = {}
    next_h = [1]

    class FakeUser32:
        def OpenClipboard(self, _hwnd):
            return 1

        def CloseClipboard(self):
            return 1

        def EmptyClipboard(self):
            clipboard_mem.clear()
            return 1

        def GetClipboardData(self, fmt):
            return 99 if fmt in clipboard_mem else 0

        def SetClipboardData(self, fmt, hmem):
            raw = bytes(allocs[hmem])
            clipboard_mem[fmt] = raw.decode("utf-16-le").rstrip("\x00")
            return hmem

        def MapVirtualKeyW(self, vk, _mode):
            return vk

    class FakeKernel32:
        def GlobalAlloc(self, _flags, size):
            h = next_h[0]
            next_h[0] += 1
            allocs[h] = bytearray(size)
            return h

        def GlobalLock(self, h):
            if h == 99:
                return 0  # tested cleanly via _get_clipboard_unicode monkeypatch below
            buf = (ctypes.c_char * len(allocs[h])).from_buffer(allocs[h])
            return ctypes.addressof(buf)

        def GlobalUnlock(self, _h):
            return 1

        def GlobalFree(self, _h):
            return 0

    b = W.WindowsBackend.__new__(W.WindowsBackend)
    b._user32 = FakeUser32()
    b._kernel32 = FakeKernel32()
    b._dispatch = dispatched.extend
    seen_writes: list[str] = []
    orig_set = b._set_clipboard_unicode

    def recording_set(txt: str) -> None:
        seen_writes.append(txt)
        orig_set(txt)

    b._get_clipboard_unicode = lambda: "previous clipboard"
    b._set_clipboard_unicode = recording_set
    monkeypatch.setattr(W.time, "sleep", lambda _: None)

    sample = "function solve(arr) {\n  return arr.map((x) => x * 2);\n}"
    b._paste_text(sample)

    assert seen_writes == [sample, "previous clipboard"]
    assert clipboard_mem[W.CF_UNICODETEXT] == "previous clipboard"
    assert [inp.ki.wVk for inp in dispatched] == [
        W.VK_NAMES["control"],
        W.VK_NAMES["v"],
        W.VK_NAMES["v"],
        W.VK_NAMES["control"],
    ]


# ---------------------------------------------------------------------------
# 3. Coding Question Routing & Token Limits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "task",
    [
        "complete this question",
        "solve this coding question",
        "fix the code on screen",
        "complete this problem on leetcode",
    ],
)
def test_on_screen_coding_questions_route_to_vision_not_durable_engine(task: str):
    assert is_on_screen_coding_task(task) is True
    assert hud.should_use_durable_engine(task) is False
    assert analyze_intent(task).primary_domain in {"browser", "desktop"}


@pytest.mark.parametrize(
    "task",
    [
        "build a Python CLI calculator",
        "fix bug in calculator repository and run tests",
        "Explain Java recursion with a complete factorial example and show the result of factorial(5). Don't edit files or run commands.",
    ],
)
def test_local_coding_and_qa_tasks_route_to_durable_engine(task: str):
    assert is_on_screen_coding_task(task) is False
    assert hud.should_use_durable_engine(task) is True


def test_max_tokens_defaults_and_coding_command_budget():
    assert Config().max_tokens >= 2048
    assert BrainConfig().max_tokens >= 2048
    cmd = hud.build_run_command("solve this coding question", mode="live")
    assert "--max-tokens" in cmd
    assert int(cmd[cmd.index("--max-tokens") + 1]) >= 4096


# ---------------------------------------------------------------------------
# 4. Pure Coding Q&A Verification
# ---------------------------------------------------------------------------


def test_pure_coding_qa_passes_verify_requirements_without_files(tmp_path: Path):
    coding = CodingEngine(AuthorizationGuard(PermissionPolicy(user_id="local", workspace_root=tmp_path)))
    ok, unmet, ev = verify_requirements(
        "Explain Java recursion with a complete factorial example and show the result of factorial(5).",
        coding,
        [],
        answer="Recursion is when a method calls itself.\n```java\nint factorial(int n) { return n <= 1 ? 1 : n * factorial(n - 1); }\n```\nResult of factorial(5): 120.",
    )
    assert ok is True
    assert unmet == []
    assert any("Read-only technical answer" in e for e in ev)
