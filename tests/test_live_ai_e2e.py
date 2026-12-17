"""Live-AI End-to-End Acceptance Suite (Scenarios A-J with ZERO mocked AI responses and ZERO pre-supplied code)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from freefall.engine import (
    DurableAgentRunner,
    ModelRouter,
    PermissionPolicy,
    TaskManager,
    TaskStateStore,
    TaskStatus,
    hydrate_env_keys,
)

hydrate_env_keys()
HAS_LIVE_MODEL = bool(os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY"))

pytestmark = pytest.mark.skipif(not HAS_LIVE_MODEL, reason="No configured live AI provider API keys available")


def _live_runner(tmp_path: Path, name: str, preferred_model: str = "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free", max_turns: int = 12) -> DurableAgentRunner:
    ws = tmp_path / f"ws_{name}"
    ws.mkdir(parents=True, exist_ok=True)
    db = tmp_path / f"db_{name}.sqlite"
    policy = PermissionPolicy(
        user_id="local",
        workspace_root=ws,
        allow_fs_read=True,
        allow_fs_write=True,
        allow_terminal=True,
        allow_git=True,
        allow_desktop=True,
        allow_browser=True,
        allow_network=True,
    )
    router = ModelRouter(hydrate_env=True)
    r = DurableAgentRunner(
        policy=policy,
        store=TaskStateStore(db_path=db),
        router=router,
        preferred_model=preferred_model,
        max_wall_seconds=120.0,
    )
    r.budget_profile = "interactive"
    return r


def test_live_a_python_calculator_with_gui_and_tests(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_a")
    out = r.run("Create a Python calculator using tkinter GUI with working arithmetic functions (+, -, *, /) and automated pytest unit tests verifying the arithmetic logic cleanly. Keep core logic separable so pytest runs without opening a GUI window.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert out.models_invoked, "Live AI model must have been invoked"
    assert any(t["tool"] == "run_tests" and t["ok"] for t in out.executed_tools)


def test_live_b_responsive_web_expense_tracker_crud_persistence(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_b")
    out = r.run("Build a responsive HTML/CSS/JavaScript/React-style expense tracker web app (index.html, styles.css, app.js) with working CRUD (add/delete expenses), category filtering, and localStorage persistent storage, plus Python pytest tests verifying all required HTML/JS files and features exist cleanly.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert out.models_invoked


def test_live_c_find_and_fix_undisclosed_bug(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_c")
    ws = r.policy.workspace_root
    (ws / "inventory.py").write_text(
        "def remaining_stock(initial: int, sold: int, restocked: int) -> int:\n"
        "    # subtle bug: restocked is subtracted instead of added\n"
        "    return initial - sold - restocked\n",
        encoding="utf-8",
    )
    (ws / "test_inventory.py").write_text(
        "from inventory import remaining_stock\n"
        "def test_remaining_stock():\n"
        "    assert remaining_stock(10, 3, 5) == 12\n",
        encoding="utf-8",
    )
    out = r.run("Inspect this unfamiliar repository, run pytest, find and fix the undisclosed bug, and verify all tests pass.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert "return initial - sold + restocked" in (ws / "inventory.py").read_text(encoding="utf-8")


def test_live_d_fullstack_auth_and_sqlite_persistence(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_d")
    out = r.run("Build a full-stack Python application with secure SHA-256 salted authentication, SQLite database persistence, a responsive HTML frontend (index.html), and automated pytest tests verifying user registration, login validation, and database storage.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert out.models_invoked


def test_live_e_diagnose_and_repair_broken_build(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_e")
    ws = r.policy.workspace_root
    (ws / "broken_mod.py").write_text(
        "def compute_total(items)\n"
        "    return sum(items)\n",
        encoding="utf-8",
    )
    (ws / "test_broken_mod.py").write_text(
        "from broken_mod import compute_total\n"
        "def test_total():\n"
        "    assert compute_total([1, 2, 3]) == 6\n",
        encoding="utf-8",
    )
    out = r.run("Diagnose the broken syntax/build error in this existing project, repair it, and verify both build and pytest pass.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"


def test_live_f_add_feature_without_breaking_existing_code(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_f")
    ws = r.policy.workspace_root
    (ws / "core.py").write_text("def greet(name: str) -> str:\n    return f'Hello, {name}!'\n", encoding="utf-8")
    (ws / "billing.py").write_text("TAX_RATE = 0.18\n", encoding="utf-8")
    (ws / "test_core.py").write_text("from core import greet\ndef test_greet():\n    assert greet('Ada') == 'Hello, Ada!'\n", encoding="utf-8")
    out = r.run("Add a farewell(name: str) -> str function to core.py without modifying billing.py, and add a pytest test verifying both greet and farewell.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert (ws / "billing.py").read_text(encoding="utf-8") == "TAX_RATE = 0.18\n"


def test_live_g_solve_algorithm_problem_and_test(tmp_path: Path) -> None:
    r = _live_runner(tmp_path, "live_g")
    out = r.run("Write a Python function merge_intervals(intervals: list[list[int]]) -> list[list[int]] in solution.py and write thorough pytest test cases in test_solution.py covering overlapping, adjacent, unsorted, and empty inputs. Run pytest and ensure all pass.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert (r.policy.workspace_root / "solution.py").exists()


def test_live_h_concurrent_coding_and_research_tasks(tmp_path: Path) -> None:
    mgr = TaskManager(max_workers=2)
    try:
        r1 = _live_runner(tmp_path, "live_h1")
        r2 = _live_runner(tmp_path, "live_h2")
        f1 = mgr.submit(r1, "Create a Python palindrome checker in pal.py with pytest unit tests and run them.")
        f2 = mgr.submit(r2, "Create a Python prime factorization utility in primes.py with pytest unit tests and run them.")
        out1 = f1.result(timeout=180)
        out2 = f2.result(timeout=180)
        assert out1.verified is True and out2.verified is True
        assert out1.task_id != out2.task_id
    finally:
        mgr.shutdown()


def test_live_i_resume_interrupted_live_ai_task(tmp_path: Path) -> None:
    r1 = _live_runner(tmp_path, "live_i")
    task_id_holder: list[str] = []

    def _interrupt_on_turn2(kind: str, data: dict) -> None:
        if kind == "planned" and data.get("task_id"):
            task_id_holder.append(str(data["task_id"]))
        elif kind == "model_call" and data.get("turn", 0) >= 2 and task_id_holder:
            r1.pause(task_id_holder[0])

    out1 = r1.run("Create a Python unit converter module converter.py with pytest unit tests and run them.", on_progress=_interrupt_on_turn2)
    if out1.status == TaskStatus.PAUSED.value:
        r2 = _live_runner(tmp_path, "live_i")
        out2 = r2.resume(out1.task_id)
        assert out2.verified is True, f"Unmet: {out2.unmet_criteria}"
        assert out2.models_invoked
    else:
        assert out1.verified is True, f"Unexpected stop: {out1.status} {out1.termination_reason}"


def test_live_j_fallback_when_primary_provider_unavailable(tmp_path: Path) -> None:
    # Request nonexistent/exhausted primary model first; ModelRouter must automatically fall back to healthy OpenRouter models!
    r = _live_runner(tmp_path, "live_j", preferred_model="deepseek:deepseek-chat")
    out = r.run("Create a Python string slugify helper in slug.py with pytest tests and run pytest.")
    assert out.verified is True, f"Unmet: {out.unmet_criteria} / errors: {out.errors}"
    assert any(m.startswith("openrouter:") for m in out.models_invoked)
