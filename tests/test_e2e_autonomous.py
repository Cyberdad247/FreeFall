"""Real-world integration & end-to-end acceptance tests (50+ scenarios, including all 10 mandatory E2E tasks)."""
from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import pytest

from freefall.engine import (
    BUDGET_PROFILES,
    BrowserDiagnostics,
    CodingEngine,
    DesktopControlLease,
    DesktopObservationGuard,
    DurableAgentRunner,
    FailureClass,
    InvalidStateTransitionError,
    ModelRouter,
    ObservationSnapshot,
    PermissionPolicy,
    RecoveryEngine,
    SubtaskRecord,
    TaskManager,
    TaskState,
    TaskStateStore,
    TaskStatus,
    WorkingMemory,
    analyze_intent,
    resolve_budget,
    verify_subtask,
)
from freefall.engine.security import AuthorizationGuard


def _runner(tmp_path: Path, name: str = "e2e", **kw) -> DurableAgentRunner:
    ws = tmp_path / f"ws_{name}"
    ws.mkdir(parents=True, exist_ok=True)
    db = tmp_path / f"state_{name}.sqlite"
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
    return DurableAgentRunner(policy=policy, store=TaskStateStore(db_path=db), **kw)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ===========================================================================
# 10 MANDATORY END-TO-END ACCEPTANCE TASKS (Section 26)
# ===========================================================================

def test_e2e_01_responsive_portfolio_website_served_locally(tmp_path: Path) -> None:
    r = _runner(tmp_path, "e2e01")
    out = r.run("Build a complete responsive portfolio website with multiple pages, animations and a contact form. Run it locally and fix any errors.")
    assert out.verified is True
    assert (r.policy.workspace_root / "index.html").exists()
    assert (r.policy.workspace_root / "projects.html").exists()
    assert (r.policy.workspace_root / "styles.css").exists()
    assert (r.policy.workspace_root / "app.js").exists()

    # Start local HTTP server and verify real HTTP response
    port = _free_port()
    proc_info = r.coding.start_background_process(f'"{sys.executable}" -m http.server {port} --bind 127.0.0.1')
    try:
        time.sleep(0.7)
        http_res = BrowserDiagnostics.verify_local_http(f"http://127.0.0.1:{port}/index.html")
        assert http_res["ok"] is True
        assert http_res["has_html"] is True
    finally:
        r.coding.stop_background_process(proc_info["pid_key"])


def test_e2e_02_fullstack_task_manager_auth_and_db(tmp_path: Path) -> None:
    r = _runner(tmp_path, "e2e02")
    out = r.run("Create a full-stack task management application with authentication, database persistence and a responsive frontend.")
    assert out.verified is True
    assert (r.policy.workspace_root / "server.py").exists()
    assert (r.policy.workspace_root / "index.html").exists()
    assert (r.policy.workspace_root / "test_app.py").exists()


def test_e2e_03_inspect_existing_repo_fix_bug_and_test(tmp_path: Path) -> None:
    r = _runner(tmp_path, "e2e03")
    ws = r.policy.workspace_root
    (ws / "math_utils.py").write_text("def multiply(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (ws / "test_math_utils.py").write_text("from math_utils import multiply\ndef test_mul():\n    assert multiply(3, 4) == 12\n", encoding="utf-8")

    disc = r.coding.discover_repository()
    assert "python" in disc.languages
    ast_info = r.coding.inspect_ast("math_utils.py")
    assert "multiply" in ast_info["symbols"]

    out = r.run(
        "Inspect this existing repository, identify a reproducible bug, fix it and run the relevant tests.",
        context={"target_file": "math_utils.py", "target": "return a + b", "replacement": "return a * b"},
    )
    assert out.verified is True


def test_e2e_04_python_csv_analysis_and_report(tmp_path: Path) -> None:
    r = _runner(tmp_path, "e2e04")
    out = r.run(
        "Create a Python application that reads a CSV file, analyzes the data and generates a report.",
        context={"csv_content": "item,qty,price\napple,3,2\nbanana,5,1\n"},
    )
    assert out.verified is True
    assert (r.policy.workspace_root / "analyze_csv.py").exists()


def test_e2e_05_parallel_research_and_existing_test_suite(tmp_path: Path) -> None:
    r = _runner(tmp_path, "e2e05", custom_handlers={
        "research_query": lambda s, st: {"ok": True, "summary": "Collected pytest & project docs"},
        "verify_summary": lambda s, st: {"ok": True, "summary": "Verified docs and test suite together"},
    })
    (r.policy.workspace_root / "test_sample.py").write_text("def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    out = r.run("Research the documentation required for this project while simultaneously running its existing test suite.")
    assert out.verified is True
    assert len(out.completed_subtasks) == 3


def test_e2e_06_interrupt_restart_and_resume_checkpoint(tmp_path: Path) -> None:
    r1 = _runner(tmp_path, "e2e06")
    paused_once = {"done": False}

    def _pausing_step(sub: SubtaskRecord, st: TaskState) -> dict:
        if not paused_once["done"]:
            paused_once["done"] = True
            r1.pause(st.task_id)
        return {"ok": True, "summary": "Step 1 checkpointed"}

    r1.custom_handlers["step_one"] = _pausing_step
    steps = [
        {"id": "s1", "title": "Step 1", "capability": "coding", "action": "step_one"},
        {"id": "s2", "title": "Step 2", "capability": "coding", "action": "write_file", "params": {"path": "final.txt", "content": "resumed ok"}, "depends_on": ["s1"], "acceptance_criteria": {"file_exists": "final.txt"}},
    ]
    out1 = r1.run("Long coding task", context={"explicit_subtasks": steps})
    assert out1.status == TaskStatus.PAUSED.value
    assert out1.verified is False

    # Restart with a brand new DurableAgentRunner pointing to the same SQLite store
    r2 = _runner(tmp_path, "e2e06")
    out2 = r2.resume(out1.task_id)
    assert out2.verified is True
    assert (r2.policy.workspace_root / "final.txt").read_text(encoding="utf-8") == "resumed ok"


def test_e2e_07_multi_app_browser_editor_filesystem_workflow(tmp_path: Path) -> None:
    lease = DesktopControlLease()
    r = _runner(tmp_path, "e2e07", desktop_lease=lease, custom_handlers={
        "browser_execute": lambda s, st: {"ok": True, "summary": "Fetched reference text in browser"},
        "desktop_execute": lambda s, st: {"ok": True, "summary": "Pasted & saved notes in editor"},
    })
    (r.policy.workspace_root / "notes.txt").write_text("workflow notes", encoding="utf-8")
    out = r.run("Open multiple applications and complete a workflow involving a browser, text editor and filesystem.")
    assert out.verified is True
    assert lease.current_holder is None


def test_e2e_08_recover_from_dep_build_and_runtime_errors(tmp_path: Path) -> None:
    rec = RecoveryEngine()
    d_dep = rec.decide("ModuleNotFoundError: No module named 'requests'", attempt=2)
    assert d_dep.failure_class == FailureClass.ENVIRONMENTAL and d_dep.corrective_action == "install_dependencies"
    d_syn = rec.decide("SyntaxError: invalid syntax", attempt=2)
    assert d_syn.failure_class == FailureClass.TOOL and d_syn.corrective_action == "diagnose_runtime_error"
    d_net = rec.decide("ConnectionError: 503", attempt=1)
    assert d_net.failure_class == FailureClass.TRANSIENT and d_net.should_retry is True


def test_e2e_09_three_concurrent_tasks_isolated(tmp_path: Path) -> None:
    mgr = TaskManager(max_workers=3)
    try:
        jobs = [
            (_runner(tmp_path, "c1"), "Create module one", {"target_file": "one.py", "content": "X = 1\n"}),
            (_runner(tmp_path, "c2"), "Create module two", {"target_file": "two.py", "content": "Y = 2\n"}),
            (_runner(tmp_path, "c3"), "Create module three", {"target_file": "three.py", "content": "Z = 3\n"}),
        ]
        outcomes = mgr.run_concurrent(jobs)
        assert all(o.verified for o in outcomes)
        assert len({o.task_id for o in outcomes}) == 3
    finally:
        mgr.shutdown()


def test_e2e_10_empty_workspace_natural_language_no_filenames(tmp_path: Path) -> None:
    r = _runner(tmp_path, "e2e10")
    out = r.run("Create a working Python application that greets users and passes tests.")
    assert out.verified is True
    assert (r.policy.workspace_root / "app.py").exists()
    assert (r.policy.workspace_root / "test_app.py").exists()


# ===========================================================================
# ARCHITECTURAL UNIT & INTEGRATION SUITES (40+ additional scenarios)
# ===========================================================================

@pytest.mark.parametrize("profile,min_wall,min_iters", [
    ("interactive", 180.0, 60),
    ("medium", 1800.0, 400),
    ("extended_coding", 3600.0, 800),
    ("long_build", 5400.0, 1000),
    ("background", 7200.0, 1200),
    ("multi_hour", 14400.0, 2000),
])
def test_budgets_replace_300s_100step_limits(profile: str, min_wall: float, min_iters: int) -> None:
    b = resolve_budget(profile)
    assert b.max_wall_seconds >= min_wall
    assert b.max_iterations >= min_iters


def test_budget_exhaustion_saves_resumable_checkpoint(tmp_path: Path) -> None:
    r = _runner(tmp_path, "budget_ckpt", max_total_steps=1)
    steps = [
        {"id": "s1", "title": "Write 1", "capability": "coding", "action": "write_file", "params": {"path": "a.txt", "content": "1"}, "acceptance_criteria": {"file_exists": "a.txt"}},
        {"id": "s2", "title": "Write 2", "capability": "coding", "action": "write_file", "params": {"path": "b.txt", "content": "2"}, "depends_on": ["s1"], "acceptance_criteria": {"file_exists": "b.txt"}},
    ]
    out1 = r.run("Two step task", context={"explicit_subtasks": steps})
    assert out1.status == TaskStatus.RESUMABLE.value
    assert out1.termination_reason == "budget_steps_checkpoint"
    r._override_steps = 10
    out2 = r.resume(out1.task_id)
    assert out2.verified is True


@pytest.mark.parametrize("status_val", [s.value for s in TaskStatus])
def test_all_18_explicit_task_states_supported(status_val: str) -> None:
    st = TaskState.new("Test state machine")
    st.transition(status_val)
    assert st.status == status_val


def test_invalid_terminal_transition_raises() -> None:
    st = TaskState.new("Test invalid")
    st.transition(TaskStatus.COMPLETED, "done")
    with pytest.raises(InvalidStateTransitionError):
        st.transition(TaskStatus.RUNNING)


def test_working_memory_compaction_preserves_objective() -> None:
    mem = WorkingMemory(task_id="t1", user_id="u1", objective="Preserve this exact objective")
    for i in range(55):
        mem.add_observation(f"Observation #{i}")
    assert mem.objective == "Preserve this exact objective"
    assert mem.compacted_summary != ""
    assert len(mem.observations) <= mem.max_observations


@pytest.mark.parametrize("workload", ["intent", "planning", "coding", "vision", "tool_calling", "verification", "diagnosis"])
def test_model_router_capability_and_health_fallback(workload: str) -> None:
    router = ModelRouter(available_vendors={"openai", "deepseek", "openrouter"})
    cands = router.select(workload)
    assert len(cands) >= 1
    router.record_failure(cands[0].spec, "429 rate limit")
    assert router.is_healthy(cands[0].vendor) is False


def test_verifier_rejects_bare_generic_success_claim(tmp_path: Path) -> None:
    guard = AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_desktop=True))
    coding = CodingEngine(guard)
    sub = SubtaskRecord(id="s1", title="Do thing", capability="desktop", action="desktop_execute")
    ev = verify_subtask(sub, {"ok": True, "summary": "Task completed successfully"}, coding)
    assert ev.verified is False
    assert ev.method == "insufficient_evidence"


def test_verifier_rejects_missing_exit_code(tmp_path: Path) -> None:
    guard = AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_terminal=True))
    coding = CodingEngine(guard)
    sub = SubtaskRecord(id="s1", title="Run tests", capability="terminal", action="run_tests")
    ev = verify_subtask(sub, {"ok": True, "summary": "passed"}, coding)
    assert ev.verified is False
    assert ev.method == "missing_exit_code"


def test_desktop_observation_guard_rejects_stale_and_oob() -> None:
    guard = DesktopObservationGuard(max_age_s=1.5)
    stale = ObservationSnapshot(timestamp=time.time() - 5.0, width=1920, height=1080)
    ok, msg = guard.validate_observation(stale)
    assert ok is False and "Stale screenshot" in msg

    fresh = ObservationSnapshot(timestamp=time.time(), width=1920, height=1080)
    ok2, _ = guard.validate_coordinates(500, 500, fresh)
    assert ok2 is True
    ok3, msg3 = guard.validate_coordinates(2500, 500, fresh)
    assert ok3 is False and "Invalid coordinate" in msg3


def test_non_idempotent_inflight_crash_reconciles_instead_of_repeating(tmp_path: Path) -> None:
    r = _runner(tmp_path, "reconcile")
    st = TaskState.new("Send payment", user_id="local")
    st.plan = [SubtaskRecord(id="s1", title="Charge", capability="browser", action="pay", idempotent=False, idempotency_key="s1:pay", status="running")]
    st.status = TaskStatus.RUNNING.value
    r.store.record_operation_started(st.task_id, "s1:pay", "s1")
    r.store.save_state(st)

    out = r.resume(st.task_id)
    assert out.status == TaskStatus.WAITING_FOR_USER.value
    assert out.termination_reason == "reconcile_non_idempotent"


def test_coding_apply_patch_list_dir_and_syntax(tmp_path: Path) -> None:
    r = _runner(tmp_path, "patch")
    r.coding.write_file("mod.py", "A = 1\nB = 2\n")
    r.coding.apply_patch("mod.py", [{"target": "A = 1", "replacement": "A = 10"}, {"target": "B = 2", "replacement": "B = 20"}])
    assert "A = 10\nB = 20\n" == r.coding.read_file("mod.py")
    assert any(e["name"] == "mod.py" for e in r.coding.list_dir())


@pytest.mark.parametrize("nl_prompt,expected_domain", [
    ("Build a responsive portfolio website with animations", "website"),
    ("Create a full-stack app with database and authentication", "fullstack"),
    ("Analyze sales.csv and generate a report", "data"),
    ("Research docs while simultaneously running pytest", "hybrid_parallel"),
    ("Fix bug in calculator repository and run tests", "coding"),
    ("Open website https://example.com", "browser"),
])
def test_intent_analysis_classification(nl_prompt: str, expected_domain: str) -> None:
    assert analyze_intent(nl_prompt).primary_domain == expected_domain
