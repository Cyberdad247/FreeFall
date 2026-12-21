"""Validation suite for completion contract, truncation continuation, self-repair, chunked writes, stall detection, and trace logging."""
from __future__ import annotations

import json
from pathlib import Path

from freefall.engine import (
    DurableAgentRunner,
    ModelRouter,
    PermissionPolicy,
    TaskStateStore,
    TaskStatus,
)
from freefall.providers.base import Message


def _runner(tmp_path: Path, name: str, caller, *, max_steps: int | None = None) -> DurableAgentRunner:
    ws = tmp_path / f"ws_{name}"
    ws.mkdir(parents=True, exist_ok=True)
    db = tmp_path / f"{name}.sqlite"
    return DurableAgentRunner(
        policy=PermissionPolicy(
            user_id="local",
            workspace_root=ws,
            allow_fs_read=True,
            allow_fs_write=True,
            allow_terminal=True,
            allow_git=True,
        ),
        store=TaskStateStore(db_path=db),
        router=ModelRouter(available_vendors={"openrouter"}, hydrate_env=False),
        model_caller=caller,
        max_total_steps=max_steps,
    )


def test_multifile_coding_task_with_checklist_and_trace(tmp_path: Path) -> None:
    turn = {"n": 0}
    phases: list[str] = []

    def _caller(_cand, _msgs, _mt):
        turn["n"] += 1
        if turn["n"] == 1:
            return json.dumps({
                "thought": "Create plan and write helper + app + test files.",
                "plan_steps": [
                    {"id": "s1", "title": "Write math helper", "status": "in_progress"},
                    {"id": "s2", "title": "Write CLI app", "status": "pending"},
                    {"id": "s3", "title": "Write and run pytest suite", "status": "pending"},
                ],
                "status": "continue",
                "tool_calls": [
                    {"tool": "write_file", "args": {"path": "ops.py", "content": "def square(x: int) -> int:\n    return x * x\n"}},
                    {"tool": "write_file", "args": {"path": "cli.py", "content": "from ops import square\nprint(square(int(input())))\n"}},
                    {"tool": "write_file", "args": {"path": "test_ops.py", "content": "from ops import square\ndef test_sq():\n    assert square(5) == 25\n"}},
                ],
            })
        if turn["n"] == 2:
            return json.dumps({
                "thought": "Run tests and stdin CLI smoke test.",
                "plan_steps": [
                    {"id": "s1", "title": "Write math helper", "status": "done"},
                    {"id": "s2", "title": "Write CLI app", "status": "done"},
                    {"id": "s3", "title": "Write and run pytest suite", "status": "in_progress"},
                ],
                "status": "continue",
                "tool_calls": [
                    {"tool": "run_terminal", "args": {"command": "python cli.py", "stdin": "6\n"}},
                    {"tool": "run_tests", "args": {}},
                ],
            })
        return json.dumps({
            "thought": "All steps done and verified.",
            "plan_steps": [
                {"id": "s1", "title": "Write math helper", "status": "done"},
                {"id": "s2", "title": "Write CLI app", "status": "done"},
                {"id": "s3", "title": "Write and run pytest suite", "status": "done"},
            ],
            "tool_calls": [
                {
                    "tool": "finish_task",
                    "args": {
                        "summary": "Implemented ops.py, cli.py, and test_ops.py; stdin test output 36 and pytest passed.",
                        "evidence": ["ops.py", "cli.py", "test_ops.py", "1 passed"],
                    },
                }
            ],
        })

    r = _runner(tmp_path, "multifile", _caller)
    out = r.run(
        "Build a multi-file Python square calculator CLI app with tests",
        on_progress=lambda k, d: phases.append(d.get("phase", k)) if k == "status" else None,
    )
    assert out.verified is True
    assert out.status == TaskStatus.COMPLETED.value
    assert "cli.py" in out.answer and "36" in out.answer
    assert "planning" in phases and "running" in phases and "verifying" in phases
    trace_file = Path(out.trace_summary["trace_path"])
    assert trace_file.exists()
    trace_lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert any(ev["event"] == "model_response" and ev.get("finish_reason") == "stop" for ev in trace_lines)
    assert trace_lines[-1]["event"] == "task_exit" and trace_lines[-1]["outcome"] == "completed"


def test_self_repair_fixes_broken_code_and_recovers(tmp_path: Path) -> None:
    turn = {"n": 0}
    phases: list[str] = []
    seen_error_in_context = {"ok": False}

    def _caller(_cand, msgs, _mt):
        turn["n"] += 1
        joined = "\n".join(m.content for m in msgs)
        if turn["n"] == 1:
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Create module and tests", "status": "in_progress"}],
                "tool_calls": [
                    {"tool": "write_file", "args": {"path": "buggy.py", "content": "def double(x: int) -> int:\n    return x + 1\n"}},
                    {"tool": "write_file", "args": {"path": "test_buggy.py", "content": "from buggy import double\ndef test_d():\n    assert double(4) == 8\n"}},
                    {"tool": "run_tests", "args": {}},
                ],
            })
        if turn["n"] == 2:
            if "assert 5 == 8" in joined or "AssertionError" in joined:
                seen_error_in_context["ok"] = True
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Create module and tests", "status": "in_progress"}],
                "tool_calls": [
                    {"tool": "apply_patch", "args": {"path": "buggy.py", "target": "return x + 1", "replacement": "return x * 2"}},
                    {"tool": "run_tests", "args": {}},
                ],
            })
        return json.dumps({
            "plan_steps": [{"id": "s1", "title": "Create module and tests", "status": "done"}],
            "tool_calls": [
                {"tool": "finish_task", "args": {"summary": "Fixed double(x) bug in buggy.py and verified 1 test passed.", "evidence": ["1 passed"]}}
            ],
        })

    r = _runner(tmp_path, "repair", _caller)
    out = r.run(
        "Create buggy.py and fix any failing pytest tests",
        on_progress=lambda k, d: phases.append(d.get("phase", "")) if k == "status" else None,
    )
    assert out.verified is True
    assert seen_error_in_context["ok"] is True
    assert "repairing" in phases


def test_five_failed_repairs_marks_step_failed_never_success(tmp_path: Path) -> None:
    def _always_failing(_cand, _msgs, _mt):
        return json.dumps({
            "plan_steps": [{"id": "s1", "title": "Run broken command", "status": "in_progress"}],
            "tool_calls": [{"tool": "run_terminal", "args": {"command": "python -c \"raise RuntimeError('boom')\""}}],
        })

    r = _runner(tmp_path, "fail5", _always_failing, max_steps=10)
    out = r.run("Run a Python script and verify it works")
    assert out.verified is False
    assert out.status == TaskStatus.FAILED.value
    assert out.termination_reason == "max_repairs_exceeded"
    loaded = r.store.load_state(out.task_id)
    assert loaded is not None and loaded.plan[0].status == "failed"


def test_truncated_response_auto_continues_and_stitches(tmp_path: Path) -> None:
    full_payload = json.dumps({
        "plan_steps": [{"id": "s1", "title": "Write large chunked module and test", "status": "done"}],
        "tool_calls": [
            {"tool": "write_file", "args": {"path": "big.py", "content": "PART1 = 'alpha'\n"}},
            {"tool": "append_file", "args": {"path": "big.py", "content": "PART2 = 'beta'\n"}},
            {"tool": "write_file", "args": {"path": "test_big.py", "content": "import big\ndef test_parts():\n    assert big.PART1 == 'alpha' and big.PART2 == 'beta'\n"}},
            {"tool": "run_tests", "args": {}},
            {"tool": "finish_task", "args": {"summary": "Wrote big.py in chunks, validated syntax, and passed pytest.", "evidence": ["big.py", "1 passed"]}},
        ],
    })
    split_at = len(full_payload) // 2
    calls = {"n": 0}

    def _truncating_caller(_cand, _msgs, _mt):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"text": full_payload[:split_at], "finish_reason": "length"}
        return {"text": full_payload[split_at:], "finish_reason": "stop"}

    r = _runner(tmp_path, "trunc", _truncating_caller)
    out = r.run("Create big.py in chunks with pytest tests")
    assert calls["n"] == 2
    assert out.verified is True
    assert (r.policy.workspace_root / "big.py").read_text(encoding="utf-8") == "PART1 = 'alpha'\nPART2 = 'beta'\n"
    trace_lines = [json.loads(line) for line in Path(out.trace_summary["trace_path"]).read_text(encoding="utf-8").splitlines()]
    assert any(ev.get("continuations") == 1 for ev in trace_lines if ev["event"] == "model_response")


def test_premature_plain_text_and_unfinished_checklist_rejected(tmp_path: Path) -> None:
    turn = {"n": 0}

    def _premature_caller(_cand, _msgs, _mt):
        turn["n"] += 1
        if turn["n"] == 1:
            return "I'm done! Everything looks great."  # plain text reply with NO tool call -> must NOT stop!
        if turn["n"] == 2:
            # Calls finish_task while step s1 is still 'in_progress' and no code/tests exist -> must be rejected!
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Implement adder and tests", "status": "in_progress"}],
                "tool_calls": [{"tool": "finish_task", "args": {"summary": "All set"}}],
            })
        if turn["n"] == 3:
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Implement adder and tests", "status": "done"}],
                "tool_calls": [
                    {"tool": "write_file", "args": {"path": "adder.py", "content": "def add(a: int, b: int) -> int:\n    return a + b\n"}},
                    {"tool": "write_file", "args": {"path": "test_adder.py", "content": "from adder import add\ndef test_a():\n    assert add(2, 3) == 5\n"}},
                    {"tool": "run_tests", "args": {}},
                    {"tool": "finish_task", "args": {"summary": "Implemented add(a, b) in adder.py and passed pytest.", "evidence": ["1 passed"]}},
                ],
            })
        raise AssertionError("Should have finished on turn 3")

    r = _runner(tmp_path, "premature", _premature_caller)
    out = r.run("Write adder.py with pytest unit tests and verify")
    assert turn["n"] == 3
    assert out.verified is True
    assert out.status == TaskStatus.COMPLETED.value


def test_iteration_cap_reports_incomplete_with_remaining_steps(tmp_path: Path) -> None:
    def _never_finishes(_cand, _msgs, _mt):
        return json.dumps({
            "plan_steps": [
                {"id": "s1", "title": "Create module", "status": "done"},
                {"id": "s2", "title": "Write integration tests", "status": "pending"},
            ],
            "tool_calls": [{"tool": "list_directory", "args": {}}],
        })

    r = _runner(tmp_path, "cap", _never_finishes, max_steps=2)
    out = r.run("Build module and integration tests")
    assert out.verified is False
    assert out.status == TaskStatus.INCOMPLETE.value
    assert any("s2" in s for s in out.pending_subtasks)
    assert "s2" in out.termination_explanation
