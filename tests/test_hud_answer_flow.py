"""Regression tests for Freefall HUD answer delivery, failure handling, and cancellation."""
from __future__ import annotations

import json
import sys
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

import pytest

import freefall_hud as hud_mod
from freefall.engine import DurableAgentRunner, ModelRouter, PermissionPolicy, TaskStateStore


@pytest.fixture(scope="module")
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


MULTILINE_JAVA_ANSWER = """Java recursion occurs when a method calls itself with a smaller subproblem until reaching a base case.

```java
public class Factorial {
    public static long factorial(int n) {
        if (n <= 1) {
            return 1;
        }
        return n * factorial(n - 1);
    }

    public static void main(String[] args) {
        System.out.println("factorial(5) = " + factorial(5));
    }
}
```

Result: `factorial(5)` = **120** (`5 * 4 * 3 * 2 * 1`)."""


def _drain_hud_events(hud: hud_mod.FreefallHUD, timeout_s: float = 4.0) -> list[dict]:
    seen: list[dict] = []
    orig_handle = hud._handle_event

    def _recording_handle(ev: dict) -> None:
        seen.append(ev)
        orig_handle(ev)

    hud._handle_event = _recording_handle  # type: ignore[method-assign]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        hud.root.update()
        if any(e.get("kind") == "exit" for e in seen):
            hud._handle_event = orig_handle  # type: ignore[method-assign]
            return seen
        time.sleep(0.02)
    hud._handle_event = orig_handle  # type: ignore[method-assign]
    raise AssertionError(f"Timed out waiting for exit event; seen={seen}")


def test_runner_preserves_multiline_answer_without_edits_or_commands(tmp_path: Path) -> None:
    def _mock_model(_cand, _msgs, _max_tokens) -> str:
        return json.dumps({
            "thought": "Answer Java recursion question without editing files or running commands.",
            "status": "complete",
            "tool_calls": [
                {"tool": "finish_task", "args": {"summary": MULTILINE_JAVA_ANSWER}},
            ],
            "summary": MULTILINE_JAVA_ANSWER,
        })

    runner = DurableAgentRunner(
        policy=PermissionPolicy(workspace_root=tmp_path, allow_fs_read=True, allow_fs_write=True, allow_terminal=True),
        store=TaskStateStore(db_path=tmp_path / "s.sqlite"),
        router=ModelRouter(available_vendors={"openrouter"}, hydrate_env=False),
        model_caller=_mock_model,
    )
    out = runner.run("Explain Java recursion with a complete factorial example and show the result of factorial(5). Don't edit files or run commands.")
    assert out.verified is True
    assert out.executed_tools == []
    assert out.answer == MULTILINE_JAVA_ANSWER
    assert "```java" in out.answer and "factorial(5)" in out.answer and "120" in out.answer
    assert out.summary != out.answer  # distinct execution summary


def test_hud_emits_result_once_before_exit_and_keeps_copyable_answer_at_ready(tmp_path: Path, tk_root: tk.Tk) -> None:
    root = tk.Toplevel(tk_root)
    root.withdraw()
    try:
        hud = hud_mod.FreefallHUD(root)
        hud.settings["permissions_granted"] = True
        hud.entry.delete(0, tk.END)
        hud._has_placeholder = False
        hud.entry.insert(0, "Explain Java recursion...")

        def _fake_model(_cand, _msgs, _max_tokens) -> str:
            return json.dumps({
                "thought": "Provide Java factorial answer cleanly.",
                "status": "complete",
                "tool_calls": [{"tool": "finish_task", "args": {"summary": MULTILINE_JAVA_ANSWER}}],
                "summary": MULTILINE_JAVA_ANSWER,
            })

        def _make_runner(*args, **kwargs):
            kwargs["store"] = TaskStateStore(db_path=tmp_path / "hud.sqlite")
            kwargs["router"] = ModelRouter(available_vendors={"openrouter"}, hydrate_env=False)
            kwargs["model_caller"] = _fake_model
            return DurableAgentRunner(*args, **kwargs)

        with patch.object(hud_mod, "resolve_task_workspace", return_value=tmp_path), patch.object(hud_mod, "DurableAgentRunner", side_effect=_make_runner):
            hud._start_durable_engine_task(
                "Explain Java recursion with a complete factorial example and show the result of factorial(5). Don't edit files or run commands."
            )
            seen = _drain_hud_events(hud)

        kinds = [e["kind"] for e in seen]
        assert "done" not in kinds
        assert kinds.count("result") == 1
        assert kinds.index("result") < kinds.index("exit")
        assert seen[kinds.index("exit")]["code"] == 0

        # HUD returned to Ready, cleared input, kept multiline answer readable and copyable
        assert hud._status_text == "Ready"
        assert hud._has_placeholder is True
        assert hud._reply_text == MULTILINE_JAVA_ANSWER
        assert hud.reply_box.get("1.0", "end-1c") == MULTILINE_JAVA_ANSWER
        assert hud._reply_height() > 120  # expanded for multiline answer

        # Read-only copyable check
        class _Evt:
            state = 0x4
            keysym = "c"
        assert hud._on_reply_key(_Evt()) is None  # Ctrl+C allowed
        _Evt.state = 0
        _Evt.keysym = "a"
        assert hud._on_reply_key(_Evt()) == "break"  # Typing blocked
    finally:
        hud._hotkey_stop.set()
        root.destroy()


def test_hud_failure_clears_stale_answer_and_never_substitutes_success(tmp_path: Path, tk_root: tk.Tk) -> None:
    root = tk.Toplevel(tk_root)
    root.withdraw()
    try:
        hud = hud_mod.FreefallHUD(root)
        hud._show_reply("STALE PREVIOUS ANSWER")

        def _make_failing_runner(*args, **kwargs):
            kwargs["store"] = TaskStateStore(db_path=tmp_path / "fail.sqlite")
            kwargs["router"] = ModelRouter(available_vendors=set(), hydrate_env=False)
            return DurableAgentRunner(*args, **kwargs)

        with patch.object(hud_mod, "resolve_task_workspace", return_value=tmp_path), patch.object(hud_mod, "DurableAgentRunner", side_effect=_make_failing_runner):
            hud._start_durable_engine_task("Write a Python calculator with pytest tests.")
            seen = _drain_hud_events(hud)

        kinds = [e["kind"] for e in seen]
        assert "result" not in kinds
        assert any(e["kind"] == "exit" and e["code"] != 0 for e in seen)
        assert "STALE PREVIOUS ANSWER" not in hud._reply_text
        assert hud._status_text != "Ready"
    finally:
        hud._hotkey_stop.set()
        root.destroy()


def test_hud_cancellation_drops_stale_answer_and_never_emits_result(tmp_path: Path, tk_root: tk.Tk) -> None:
    root = tk.Toplevel(tk_root)
    root.withdraw()
    try:
        hud = hud_mod.FreefallHUD(root)
        hud._show_reply("STALE PREVIOUS ANSWER")

        def _slow_model(_cand, _msgs, _max_tokens) -> str:
            time.sleep(0.25)
            return json.dumps({
                "status": "complete",
                "tool_calls": [{"tool": "finish_task", "args": {"summary": MULTILINE_JAVA_ANSWER}}],
                "summary": MULTILINE_JAVA_ANSWER,
            })

        def _make_runner(*args, **kwargs):
            kwargs["store"] = TaskStateStore(db_path=tmp_path / "cancel.sqlite")
            kwargs["router"] = ModelRouter(available_vendors={"openrouter"}, hydrate_env=False)
            kwargs["model_caller"] = _slow_model
            return DurableAgentRunner(*args, **kwargs)

        with patch.object(hud_mod, "resolve_task_workspace", return_value=tmp_path), patch.object(hud_mod, "DurableAgentRunner", side_effect=_make_runner):
            hud._start_durable_engine_task(
                "Explain Java recursion with a complete factorial example and show the result of factorial(5). Don't edit files or run commands."
            )
            time.sleep(0.05)
            hud._stop_task()
            seen = _drain_hud_events(hud)

        kinds = [e["kind"] for e in seen]
        assert "result" not in kinds
        assert hud._reply_text == ""
        assert hud.reply_box.get("1.0", "end-1c") == ""
        assert hud._status_text == "Ready"
    finally:
        hud._hotkey_stop.set()
        root.destroy()


def test_hud_missing_answer_never_substitutes_generic_success(tmp_path: Path, tk_root: tk.Tk) -> None:
    root = tk.Toplevel(tk_root)
    root.withdraw()
    try:
        hud = hud_mod.FreefallHUD(root)
        from freefall.engine.runner import RunOutcome

        class _StubRunner:
            def run(self, _task, on_progress=None):
                if on_progress:
                    on_progress("planned", {"task_id": "t_empty", "subtasks": 1})
                return RunOutcome(task_id="t_empty", status="completed", verified=True, summary="Completed and verified in workspace.", answer="")

        with patch.object(hud_mod, "resolve_task_workspace", return_value=tmp_path), patch.object(hud_mod, "DurableAgentRunner", return_value=_StubRunner()):
            hud._start_durable_engine_task("Run some coding task")
            seen = _drain_hud_events(hud)

        kinds = [e["kind"] for e in seen]
        assert "result" not in kinds
        assert "done" not in kinds
        assert any(e["kind"] == "exit" and e["code"] == 1 for e in seen)
        assert "Completed and verified" not in hud._reply_text
        assert "without returning a user-facing answer" in hud._reply_text
    finally:
        hud._hotkey_stop.set()
        root.destroy()
