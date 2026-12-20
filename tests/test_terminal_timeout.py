import subprocess
import time

from freefall.engine.coding import CodingEngine
from freefall.engine.security import AuthorizationGuard, PermissionPolicy


def test_timeout_preserves_partial_unicode_and_stderr(monkeypatch, tmp_path):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 0.1, output="marker ●".encode("utf-8"), stderr=b"warning\n")
    monkeypatch.setattr("freefall.engine.coding._run_command", timeout)
    policy = PermissionPolicy(workspace_root=tmp_path, allow_terminal=True)
    engine = CodingEngine(AuthorizationGuard(policy))
    result = engine.run_terminal("echo hello", timeout_s=0.1)
    assert result.timed_out
    assert result.exit_code == 124
    assert result.stdout == "marker ●"
    assert "warning" in result.stderr


def test_real_terminal_timeout_returns_promptly(tmp_path):
    script = tmp_path / "sleeper.py"
    script.write_text("import time\nfrom pathlib import Path\nprint('started', flush=True)\ntime.sleep(4)\nPath('late.txt').write_text('late')\n", encoding="utf-8")
    policy = PermissionPolicy(workspace_root=tmp_path, allow_terminal=True)
    engine = CodingEngine(AuthorizationGuard(policy))
    started = time.monotonic()
    result = engine.run_terminal("python -u sleeper.py", timeout_s=0.5)
    elapsed = time.monotonic() - started
    assert result.timed_out
    assert "started" in result.stdout
    assert elapsed < 2.5, f"timeout took {elapsed:.2f}s"
    time.sleep(4.2)
    assert not (tmp_path / "late.txt").exists()

def test_real_terminal_success_with_stdin(tmp_path):
    script = tmp_path / "read_stdin.py"
    script.write_text("import sys\nprint(sys.stdin.read())\n", encoding="utf-8")
    policy = PermissionPolicy(workspace_root=tmp_path, allow_terminal=True)
    engine = CodingEngine(AuthorizationGuard(policy))
    result = engine.run_terminal("python read_stdin.py", timeout_s=5, stdin_text="hello")
    assert result.exit_code == 0
    assert not result.timed_out
    assert result.stdout.strip() == "hello"

def test_stop_background_process_ends_child(tmp_path):
    import sys
    script = tmp_path / "sleeper.py"
    script.write_text("import time\nfrom pathlib import Path\nPath('ready.txt').write_text('ready')\ntime.sleep(3)\nPath('late.txt').write_text('late')\n", encoding="utf-8")
    policy = PermissionPolicy(workspace_root=tmp_path, allow_terminal=True)
    engine = CodingEngine(AuthorizationGuard(policy))
    started = engine.start_background_process(f'"{sys.executable}" -u sleeper.py')
    deadline = time.monotonic() + 2
    while not (tmp_path / "ready.txt").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        assert (tmp_path / "ready.txt").exists()
    finally:
        result = engine.stop_background_process(started["pid_key"])
    assert result["stopped"]
    time.sleep(3.2)
    assert not (tmp_path / "late.txt").exists()

def test_stop_background_failure_retains_tracking(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace
    import freefall.engine.coding as coding
    policy = PermissionPolicy(workspace_root=tmp_path, allow_terminal=True)
    engine = CodingEngine(AuthorizationGuard(policy))
    engine._processes["fake"] = SimpleNamespace(proc=SimpleNamespace(pid=123, poll=lambda: None))
    def fail(*args, **kwargs):
        raise OSError("denied")
    target = coding.subprocess if os.name == "nt" else coding.os
    name = "run" if os.name == "nt" else "killpg"
    monkeypatch.setattr(target, name, fail)
    result = engine.stop_background_process("fake")
    assert not result["stopped"]
    assert "tree_termination_failed" in result["reason"]
    assert "fake" in engine._processes