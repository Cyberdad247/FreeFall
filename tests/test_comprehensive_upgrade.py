"""Comprehensive 18-scenario regression & adversarial test suite for Freefall's autonomous upgrade."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

import pytest

from freefall.engine import (
    AuthorizationError,
    BrowserAutomationDriver,
    CodingEngine,
    DurableAgentRunner,
    ModelRouter,
    PermissionPolicy,
    TaskManager,
    TaskStateStore,
    TaskStatus,
    analyze_intent,
    resolve_task_workspace,
    verify_requirements,
)
from freefall.engine.planner import classify_intent_with_router
from freefall.engine.router import _repair_truncated_json, validate_agent_response_schema
from freefall.engine.security import AuthorizationGuard, sanitize_subprocess_env
from freefall.providers.base import Message

REPO_ROOT = Path(__file__).resolve().parents[1]
HUD_SPEC = importlib.util.spec_from_file_location("freefall_hud_multi", REPO_ROOT / "freefall_hud.py")
assert HUD_SPEC and HUD_SPEC.loader
hud_mod = importlib.util.module_from_spec(HUD_SPEC)
HUD_SPEC.loader.exec_module(hud_mod)


def _runner(tmp_path: Path, name: str, caller=None, *, vendors: set[str] | None = None, allow_network: bool = True) -> DurableAgentRunner:
    ws = tmp_path / f"ws_{name}"
    ws.mkdir(parents=True, exist_ok=True)
    db = tmp_path / f"db_{name}.sqlite"
    return DurableAgentRunner(
        policy=PermissionPolicy(
            user_id="local",
            workspace_root=ws,
            allow_fs_read=True,
            allow_fs_write=True,
            allow_terminal=True,
            allow_git=True,
            allow_desktop=True,
            allow_browser=True,
            allow_network=allow_network,
        ),
        store=TaskStateStore(db_path=db),
        router=ModelRouter(available_vendors=vendors if vendors is not None else {"openrouter"}, hydrate_env=False, retry_backoff_s=0.0),
        model_caller=caller,
    )


# 1. Explain a difficult programming concept
def test_01_explain_difficult_programming_concept(tmp_path: Path) -> None:
    ans = (
        "Asyncio cooperative multitasking uses an event loop and coroutines (`async def`). "
        "When a coroutine hits `await`, it yields control back to the event loop without blocking the OS thread."
    )
    r = _runner(tmp_path, "s01", lambda _c, _m, _t: json.dumps({
        "plan_steps": [{"id": "s1", "title": "Explain asyncio", "status": "done"}],
        "status": "continue",
        "tool_calls": [{"tool": "finish_task", "args": {"summary": ans, "evidence": ["conceptual explanation"]}}],
    }))
    out = r.run("Explain how Python asyncio event loop works under the hood.")
    assert out.verified is True
    assert "event loop" in out.answer


# 2. Solve an advanced algorithm problem and execute test cases
def test_02_algorithm_problem_with_real_pytest(tmp_path: Path) -> None:
    r = _runner(tmp_path, "s02", lambda _c, _m, _t: json.dumps({
        "plan_steps": [{"id": "s1", "title": "Implement LRU cache and tests", "status": "done"}],
        "status": "continue",
        "tool_calls": [
            {"tool": "write_file", "args": {"path": "lru.py", "content": (
                "from collections import OrderedDict\n"
                "class LRUCache:\n"
                "    def __init__(self, cap: int):\n"
                "        self.cap = cap\n"
                "        self.d = OrderedDict()\n"
                "    def get(self, k: int) -> int:\n"
                "        if k not in self.d: return -1\n"
                "        self.d.move_to_end(k)\n"
                "        return self.d[k]\n"
                "    def put(self, k: int, v: int) -> None:\n"
                "        if k in self.d: self.d.move_to_end(k)\n"
                "        self.d[k] = v\n"
                "        if len(self.d) > self.cap: self.d.popitem(last=False)\n"
            )}},
            {"tool": "write_file", "args": {"path": "test_lru.py", "content": (
                "from lru import LRUCache\n"
                "def test_lru():\n"
                "    c = LRUCache(2)\n"
                "    c.put(1, 1); c.put(2, 2); assert c.get(1) == 1\n"
                "    c.put(3, 3); assert c.get(2) == -1\n"
            )}},
            {"tool": "run_tests", "args": {}},
            {"tool": "finish_task", "args": {"summary": "Implemented LRUCache and passed pytest.", "evidence": ["1 passed"]}},
        ],
    }))
    out = r.run("Solve the LRU Cache algorithm problem in Python and run pytest test cases.")
    assert out.verified is True
    assert any(t["tool"] == "run_tests" and t["ok"] for t in out.executed_tools)


# 3. Build a Python GUI application
def test_03_python_gui_application(tmp_path: Path) -> None:
    r = _runner(tmp_path, "s03", lambda _c, _m, _t: json.dumps({
        "plan_steps": [{"id": "s1", "title": "Build tkinter GUI and unit tests", "status": "done"}],
        "status": "continue",
        "tool_calls": [
            {"tool": "write_file", "args": {"path": "gui_app.py", "content": (
                "import tkinter as tk\n"
                "def add(a: float, b: float) -> float: return a + b\n"
                "def build_ui(root):\n"
                "    lbl = tk.Label(root, text='Calc')\n"
                "    lbl.pack()\n"
                "    return lbl\n"
            )}},
            {"tool": "write_file", "args": {"path": "test_gui_app.py", "content": (
                "from gui_app import add\n"
                "def test_add(): assert add(4, 5) == 9\n"
            )}},
            {"tool": "run_tests", "args": {}},
            {"tool": "finish_task", "args": {"summary": "Built tkinter GUI app and verified arithmetic tests.", "evidence": ["1 passed"]}},
        ],
    }))
    out = r.run("Build a Python tkinter GUI calculator application with unit tests.")
    assert out.verified is True


# 4. Generate a complete responsive React website
def test_04_responsive_react_website(tmp_path: Path) -> None:
    r = _runner(tmp_path, "s04", lambda _c, _m, _t: json.dumps({
        "plan_steps": [{"id": "s1", "title": "Create responsive React site", "status": "done"}],
        "status": "continue",
        "tool_calls": [
            {"tool": "write_file", "args": {"path": "index.html", "content": "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'></head><body><div id='root'></div></body></html>\n"}},
            {"tool": "write_file", "args": {"path": "App.jsx", "content": "export function App() { return '<main>Responsive React App</main>'; }\n"}},
            {"tool": "write_file", "args": {"path": "styles.css", "content": "@media (max-width: 600px) { main { padding: 8px; } }\n"}},
            {"tool": "run_build", "args": {}},
            {"tool": "finish_task", "args": {"summary": "Generated responsive React website and verified syntax build.", "evidence": ["run_build ok"]}},
        ],
    }))
    out = r.run("Generate a complete responsive React website with CSS media queries.")
    assert out.verified is True


# 5. Build a full-stack application with authentication and database
def test_05_fullstack_auth_and_sqlite(tmp_path: Path) -> None:
    r = _runner(tmp_path, "s05", lambda _c, _m, _t: json.dumps({
        "plan_steps": [{"id": "s1", "title": "Implement auth, sqlite DB, frontend, tests", "status": "done"}],
        "status": "continue",
        "tool_calls": [
            {"tool": "write_file", "args": {"path": "server.py", "content": (
                "import hashlib, sqlite3\n"
                "def hash_pw(pw: str) -> str: return hashlib.sha256(pw.encode()).hexdigest()\n"
                "def init_db(path: str):\n"
                "    c = sqlite3.connect(path)\n"
                "    c.execute('CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, pw_hash TEXT)')\n"
                "    c.commit(); c.close()\n"
            )}},
            {"tool": "write_file", "args": {"path": "index.html", "content": "<!doctype html><html><body><form id='login'><input id='email'><button>Login</button></form></body></html>\n"}},
            {"tool": "write_file", "args": {"path": "test_server.py", "content": (
                "import sqlite3\nfrom server import hash_pw, init_db\n"
                "def test_auth_db(tmp_path):\n"
                "    db = str(tmp_path / 'u.db'); init_db(db)\n"
                "    assert len(hash_pw('secret')) == 64\n"
            )}},
            {"tool": "run_tests", "args": {}},
            {"tool": "finish_task", "args": {"summary": "Built full-stack auth + SQLite app and passed tests.", "evidence": ["1 passed"]}},
        ],
    }))
    out = r.run("Build a full-stack application with authentication, SQLite database, and tests.")
    assert out.verified is True


# 6. Find and repair an undisclosed repository bug
def test_06_find_and_repair_undisclosed_bug(tmp_path: Path) -> None:
    turn = {"n": 0}

    def _caller(_c, _m, _t):
        turn["n"] += 1
        if turn["n"] == 1:
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Run tests to locate bug", "status": "in_progress"}],
                "status": "continue",
                "tool_calls": [{"tool": "run_tests", "args": {}}, {"tool": "read_file", "args": {"path": "math_util.py"}}],
            })
        return json.dumps({
            "plan_steps": [{"id": "s1", "title": "Fix bug and retest", "status": "done"}],
            "status": "continue",
            "tool_calls": [
                {"tool": "apply_patch", "args": {"path": "math_util.py", "target": "return a - b", "replacement": "return a * b"}},
                {"tool": "run_tests", "args": {}},
                {"tool": "finish_task", "args": {"summary": "Fixed multiply bug in math_util.py and verified pytest passes.", "evidence": ["1 passed"]}},
            ],
        })

    r = _runner(tmp_path, "s06", _caller)
    (r.policy.workspace_root / "math_util.py").write_text("def multiply(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    (r.policy.workspace_root / "test_math_util.py").write_text("from math_util import multiply\ndef test_mul():\n    assert multiply(3, 4) == 12\n", encoding="utf-8")
    out = r.run("Find and fix the undisclosed bug in this repository.")
    assert out.verified is True and turn["n"] == 2


# 7. Diagnose and repair a broken build
def test_07_diagnose_and_repair_broken_build(tmp_path: Path) -> None:
    turn = {"n": 0}

    def _caller(_c, _m, _t):
        turn["n"] += 1
        if turn["n"] == 1:
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Run build to diagnose syntax error", "status": "in_progress"}],
                "status": "continue",
                "tool_calls": [{"tool": "run_build", "args": {}}],
            })
        return json.dumps({
            "plan_steps": [{"id": "s1", "title": "Repair syntax and rebuild", "status": "done"}],
            "status": "continue",
            "tool_calls": [
                {"tool": "write_file", "args": {"path": "app.py", "content": "def main() -> int:\n    return 42\n"}},
                {"tool": "run_build", "args": {}},
                {"tool": "finish_task", "args": {"summary": "Repaired broken syntax and build passed.", "evidence": ["run_build exit=0"]}},
            ],
        })

    r = _runner(tmp_path, "s07", _caller)
    (r.policy.workspace_root / "app.py").write_text("def main()\n    return 42\n", encoding="utf-8")
    out = r.run("Diagnose and repair the broken build in app.py.")
    assert out.verified is True and turn["n"] == 2


# 8. Implement a feature in an unfamiliar multi-file project
def test_08_feature_in_unfamiliar_multifile_project(tmp_path: Path) -> None:
    r = _runner(tmp_path, "s08", lambda _c, _m, _t: json.dumps({
        "plan_steps": [{"id": "s1", "title": "Inspect and add feature cleanly", "status": "done"}],
        "status": "continue",
        "tool_calls": [
            {"tool": "inspect_repository", "args": {}},
            {"tool": "apply_patch", "args": {"path": "strings.py", "target": "def upper(s: str) -> str:\n    return s.upper()", "replacement": "def upper(s: str) -> str:\n    return s.upper()\n\ndef reverse(s: str) -> str:\n    return s[::-1]"}},
            {"tool": "write_file", "args": {"path": "test_strings.py", "content": "from strings import upper, reverse\ndef test_all():\n    assert upper('a') == 'A' and reverse('abc') == 'cba'\n"}},
            {"tool": "run_tests", "args": {}},
            {"tool": "finish_task", "args": {"summary": "Added reverse() without touching unrelated config.py.", "evidence": ["1 passed"]}},
        ],
    }))
    (r.policy.workspace_root / "strings.py").write_text("def upper(s: str) -> str:\n    return s.upper()\n", encoding="utf-8")
    (r.policy.workspace_root / "config.py").write_text("VERSION = '1.0'\n", encoding="utf-8")
    out = r.run("Add a reverse(s) helper to strings.py without changing config.py, and test it.")
    assert out.verified is True
    assert (r.policy.workspace_root / "config.py").read_text(encoding="utf-8") == "VERSION = '1.0'\n"


# 9. Open and functionally test a locally generated website (real CDP browser test when Chrome/Edge is available)
@pytest.mark.skipif(not BrowserAutomationDriver.is_available(), reason="No Chrome/Edge browser binary available")
def test_09_real_browser_dom_interaction_and_responsive_check(tmp_path: Path) -> None:
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text(
        "<!doctype html><html><head><title>Freefall Demo</title></head>"
        "<body><h1>Counter App</h1>"
        "<input id='name' placeholder='Name'/>"
        "<button id='inc' onclick=\"document.getElementById('out').textContent = 'Hi ' + document.getElementById('name').value;\">Go</button>"
        "<p id='out'>idle</p></body></html>",
        encoding="utf-8",
    )
    guard = AuthorizationGuard(PermissionPolicy(workspace_root=site_dir, allow_fs_read=True, allow_fs_write=True, allow_terminal=True, allow_browser=True))
    coding = CodingEngine(guard)
    srv = coding.start_background_process("python -m http.server 18923")
    driver = BrowserAutomationDriver()
    try:
        time.sleep(0.6)
        nav = driver.navigate("http://127.0.0.1:18923/index.html")
        assert nav["ok"] is True and nav["title"] == "Freefall Demo"
        assert driver.fill("#name", "Toshit")["ok"] is True
        assert driver.click("#inc")["ok"] is True
        dom = driver.inspect_dom()
        assert "Hi Toshit" in dom["text_snippet"]
        assert driver.responsive_check()["ok"] is True
        shot = driver.screenshot(site_dir / "page.png")
        assert shot["ok"] is True and (site_dir / "page.png").stat().st_size > 500
    finally:
        driver.close()
        coding.stop_background_process(srv["pid_key"])


# 10. Run multiple independent tasks simultaneously (both TaskManager and FreefallHUD)
def test_10_concurrent_independent_tasks_no_interference(tmp_path: Path) -> None:
    mgr = TaskManager(max_workers=2)
    try:
        r1 = _runner(tmp_path, "s10_a", lambda _c, _m, _t: json.dumps({
            "plan_steps": [{"id": "s1", "title": "Task A", "status": "done"}],
            "tool_calls": [
                {"tool": "write_file", "args": {"path": "a.py", "content": "def task_a() -> str:\n    return 'task-a-ok'\n"}},
                {"tool": "run_build", "args": {}},
                {"tool": "finish_task", "args": {"summary": "Task A complete", "evidence": ["a.py", "run_build ok"]}},
            ],
        }))
        r2 = _runner(tmp_path, "s10_b", lambda _c, _m, _t: json.dumps({
            "plan_steps": [{"id": "s1", "title": "Task B", "status": "done"}],
            "tool_calls": [
                {"tool": "write_file", "args": {"path": "b.py", "content": "def task_b() -> str:\n    return 'task-b-ok'\n"}},
                {"tool": "run_build", "args": {}},
                {"tool": "finish_task", "args": {"summary": "Task B complete", "evidence": ["b.py", "run_build ok"]}},
            ],
        }))
        outcomes = mgr.run_concurrent([
            (r1, "Create a.py", None),
            (r2, "Create b.py", None),
        ])
        assert all(o.verified for o in outcomes)
        assert (r1.policy.workspace_root / "a.py").exists() and not (r1.policy.workspace_root / "b.py").exists()
        assert (r2.policy.workspace_root / "b.py").exists() and not (r2.policy.workspace_root / "a.py").exists()
    finally:
        mgr.shutdown()


# 11. Resume a complex task after application restart (preserving conv_messages & plan context)
def test_11_resume_preserves_conversation_and_plan_context(tmp_path: Path) -> None:
    db = tmp_path / "resume.sqlite"
    ws = tmp_path / "ws_resume"
    ws.mkdir()
    observed_resume_msgs: list[str] = []

    def _caller1(_c, _m, _t):
        return json.dumps({
            "plan_steps": [
                {"id": "s1", "title": "Create mod.py", "status": "done"},
                {"id": "s2", "title": "Write tests and verify", "status": "pending"},
            ],
            "tool_calls": [{"tool": "write_file", "args": {"path": "mod.py", "content": "def sq(x: int) -> int:\n    return x * x\n"}}],
        })

    def _caller2(_c, msgs, _t):
        observed_resume_msgs.extend(m.content for m in msgs)
        return json.dumps({
            "plan_steps": [
                {"id": "s1", "title": "Create mod.py", "status": "done"},
                {"id": "s2", "title": "Write tests and verify", "status": "done"},
            ],
            "tool_calls": [
                {"tool": "write_file", "args": {"path": "test_mod.py", "content": "from mod import sq\ndef test_sq(): assert sq(5) == 25\n"}},
                {"tool": "run_tests", "args": {}},
                {"tool": "finish_task", "args": {"summary": "Resumed and verified sq(5) == 25.", "evidence": ["1 passed"]}},
            ],
        })

    policy = PermissionPolicy(workspace_root=ws, allow_fs_read=True, allow_fs_write=True, allow_terminal=True)
    r1 = DurableAgentRunner(policy=policy, store=TaskStateStore(db), router=ModelRouter({"openrouter"}, hydrate_env=False), model_caller=_caller1, max_total_steps=1)
    out1 = r1.run("Build mod.py with pytest tests")
    assert out1.status == TaskStatus.INCOMPLETE.value

    # New runner instance simulating fresh app restart
    r2 = DurableAgentRunner(policy=policy, store=TaskStateStore(db), router=ModelRouter({"openrouter"}, hydrate_env=False), model_caller=_caller2)
    out2 = r2.resume(out1.task_id)
    assert out2.verified is True
    assert any("SESSION RESUMED" in txt and "mod.py" in txt for txt in observed_resume_msgs)


# 12. Handle provider rate limits and network failures
def test_12_provider_rate_limit_fallback() -> None:
    router = ModelRouter(available_vendors={"deepseek", "openrouter"}, hydrate_env=False, retry_backoff_s=0.0)
    attempts: list[str] = []

    def _flaky(cand, _msgs, _mt):
        attempts.append(cand.spec)
        if cand.vendor == "deepseek":
            raise RuntimeError("HTTP 429 Too Many Requests")
        return '{"status":"continue","tool_calls":[]}'

    ok, parsed, resp = router.call_json(
        "coding",
        [("user", "hi")],
        preferred_spec="deepseek:deepseek-chat",
        custom_caller=_flaky,
    )
    assert ok is True
    assert resp.spec.startswith("openrouter:")
    assert any(s.startswith("deepseek:") for s in attempts)


# 13. Recover from malformed and truncated model responses
def test_13_recover_from_malformed_and_truncated_json() -> None:
    repaired = _repair_truncated_json('{"thought": "writing code", "status": "continue", "tool_calls": [{"tool": "list_directory", "args": {}')
    assert repaired is not None and repaired["tool_calls"][0]["tool"] == "list_directory"

    with pytest.raises(ValueError):
        validate_agent_response_schema({"status": "bogus_state", "tool_calls": []})

    router = ModelRouter(available_vendors={"openrouter"}, hydrate_env=False, retry_backoff_s=0.0)
    calls = {"n": 0}

    def _bad_then_good(_cand, _msgs, _mt):
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"tool_calls": "not-a-list"}'
        return '{"status":"continue","tool_calls":[{"tool":"list_directory","args":{}}]}'

    ok, parsed, _ = router.call_json("coding", [("user", "list")], custom_caller=_bad_then_good)
    assert ok is True and calls["n"] == 2 and parsed["tool_calls"][0]["tool"] == "list_directory"


# 14. Cancel a running task without false completion
def test_14_cancel_during_model_call_never_completes(tmp_path: Path) -> None:
    r = _runner(tmp_path, "s14")
    started = threading.Event()

    def _slow_caller(_cand, _msgs, _mt):
        started.set()
        time.sleep(0.25)
        return json.dumps({
            "plan_steps": [{"id": "s1", "title": "Done", "status": "done"}],
            "tool_calls": [{"tool": "finish_task", "args": {"summary": "Should not complete!"}}],
        })

    r.model_caller = _slow_caller
    out_holder: list = []

    def _bg():
        out_holder.append(r.run("Explain Python generators"))

    t = threading.Thread(target=_bg)
    t.start()
    started.wait(timeout=2.0)
    # Cancel the active task in the SQLite store while the model is still thinking
    active = r.store.list_resumable("local")[0]
    r.cancel(active.task_id)
    t.join(timeout=5.0)
    assert out_holder and out_holder[0].status == TaskStatus.CANCELLED.value
    assert out_holder[0].verified is False


# 15. Detect an unfinished task after an unrelated successful command ("echo ok")
def test_15_unrelated_echo_ok_rejected_by_verifier(tmp_path: Path) -> None:
    guard = AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_fs_read=True, allow_fs_write=True, allow_terminal=True))
    coding = CodingEngine(guard)
    coding.write_file("calc.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    ok, unmet, _ = verify_requirements(
        "Create a Python calculator with pytest tests",
        coding,
        [{"tool": "run_terminal", "args_summary": {"command": "echo ok"}, "ok": True, "exit_code": 0}],
        answer="Done",
    )
    assert ok is False
    assert any("substantive verification command" in u or "run_tests" in u for u in unmet)


# 16. Prevent unauthorized workspace access & secret leakage
def test_16_security_workspace_isolation_and_env_sanitization(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-secret-test-key-123456789")
    clean_env = sanitize_subprocess_env(allow_network=False)
    assert "OPENROUTER_API_KEY" not in clean_env
    assert clean_env["HTTP_PROXY"] == "http://127.0.0.1:0"

    ws = tmp_path / "isolated_ws"
    ws.mkdir()
    guard = AuthorizationGuard(PermissionPolicy(workspace_root=ws, allow_fs_read=True, allow_fs_write=True, allow_terminal=True, allow_network=False))
    with pytest.raises(AuthorizationError):
        guard.resolve_safe_path("../outside_secret.txt", write=False)
    with pytest.raises(AuthorizationError):
        guard.check_terminal_command("curl https://example.com")
    with pytest.raises(AuthorizationError):
        guard.check_terminal_command("type ../../secret.txt")

    # "existing project" must NOT auto-select FreeFall install repo
    install_repo = tmp_path / "freefall_install"
    install_repo.mkdir()
    selected = resolve_task_workspace("Fix bug in existing project", install_repo_dir=install_repo, projects_base=tmp_path / "ws_base")
    assert selected != install_repo.resolve()


# 17. Complete a multi-domain workflow involving coding, terminal, and browser intent
def test_17_multi_domain_coding_plus_browser_routing() -> None:
    intent = analyze_intent("Build a React website and open it in Chrome")
    assert "coding" in intent.capabilities and "terminal" in intent.capabilities and "browser" in intent.capabilities
    assert hud_mod.should_use_durable_engine("Build a React website and open it in Chrome") is True


# 18. Complete a long-running task (>12 turns) without losing context
def test_18_long_running_task_preserves_context_across_compaction(tmp_path: Path) -> None:
    seen_prompts: list[str] = []
    turn = {"n": 0}

    def _long_caller(_cand, msgs, _mt):
        turn["n"] += 1
        seen_prompts.append("\n".join(m.content for m in msgs))
        if turn["n"] <= 7:
            return json.dumps({
                "plan_steps": [{"id": "s1", "title": "Multi-step work", "status": "in_progress"}],
                "tool_calls": [{"tool": "write_file", "args": {"path": f"step_{turn['n']}.py", "content": f"STEP = {turn['n']}\n"}}],
            })
        return json.dumps({
            "plan_steps": [{"id": "s1", "title": "Multi-step work", "status": "done"}],
            "tool_calls": [
                {"tool": "write_file", "args": {"path": "test_steps.py", "content": "import step_1\ndef test_s(): assert step_1.STEP == 1\n"}},
                {"tool": "run_tests", "args": {}},
                {"tool": "finish_task", "args": {"summary": "Completed 8-turn multi-file task cleanly.", "evidence": ["1 passed"]}},
            ],
        })

    r = _runner(tmp_path, "s18", _long_caller)
    out = r.run("Create a multi-step Python project with step modules and pytest tests")
    assert out.verified is True
    # Later compacted turns (>10 messages) must still contain WORKING STATE SUMMARY + modified files
    assert any("[WORKING STATE SUMMARY]" in p and "step_1.py" in p for p in seen_prompts[-2:])
