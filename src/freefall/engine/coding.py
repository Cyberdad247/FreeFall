"""Dedicated authorized coding execution engine (FS, index, git, syntax, tests, build)."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .security import AuthorizationGuard, redact_secrets

SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "runs", "target"})
CODE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".html", ".css", ".md", ".toml", ".rs"})


@dataclass
class TerminalResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass
class TestRunResult:
    passed: bool
    exit_code: int
    summary: str
    output: str


@dataclass
class CodebaseIndex:
    root: Path
    files: list[str] = field(default_factory=list)
    symbols: dict[str, list[str]] = field(default_factory=dict)


class CodingEngine:
    """Authorized direct filesystem, codebase, git, terminal, and test execution."""

    def __init__(self, guard: AuthorizationGuard) -> None:
        self.guard = guard
        self.root = guard.workspace_root

    def index_codebase(self, max_files: int = 500) -> CodebaseIndex:
        self.guard.check_capability("coding")
        idx = CodebaseIndex(root=self.root)
        sym_re = re.compile(r"^\s*(?:def|async\s+def|class|function|export\s+(?:function|class|const))\s+([A-Za-z_][A-Za-z0-9_]*)")
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                p = Path(dirpath) / fn
                if p.suffix.lower() not in CODE_EXTS:
                    continue
                rel = str(p.relative_to(self.root)).replace("\\", "/")
                idx.files.append(rel)
                if p.suffix.lower() in {".py", ".ts", ".tsx", ".js", ".jsx"}:
                    try:
                        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[:300]
                        found = []
                        for line in lines:
                            m = sym_re.match(line)
                            if m:
                                found.append(m.group(1))
                        if found:
                            idx.symbols[rel] = found
                    except OSError:
                        pass
                if len(idx.files) >= max_files:
                    return idx
        return idx

    def search_code(self, pattern: str, max_hits: int = 40) -> list[dict[str, str | int]]:
        self.guard.check_capability("coding")
        rx = re.compile(pattern, re.IGNORECASE)
        hits: list[dict[str, str | int]] = []
        idx = self.index_codebase()
        for rel in idx.files:
            p = self.guard.resolve_safe_path(rel, write=False)
            try:
                for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                    if rx.search(line):
                        hits.append({"file": rel, "line": lineno, "text": line.strip()[:160]})
                        if len(hits) >= max_hits:
                            return hits
            except OSError:
                continue
        return hits

    def read_file(self, path: str | Path) -> str:
        safe = self.guard.resolve_safe_path(path, write=False)
        return safe.read_text(encoding="utf-8", errors="replace")

    def write_file(self, path: str | Path, content: str) -> Path:
        safe = self.guard.resolve_safe_path(path, write=True)
        safe.parent.mkdir(parents=True, exist_ok=True)
        safe.write_text(content, encoding="utf-8")
        return safe

    def edit_file(self, path: str | Path, target: str, replacement: str) -> Path:
        safe = self.guard.resolve_safe_path(path, write=True)
        text = safe.read_text(encoding="utf-8")
        if target not in text:
            raise ValueError(f"Target snippet not found in {safe.name}")
        safe.write_text(text.replace(target, replacement, 1), encoding="utf-8")
        return safe

    def run_terminal(self, command: str, timeout_s: float = 60.0) -> TerminalResult:
        cmd = self.guard.check_terminal_command(command)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.root),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
            return TerminalResult(
                command=redact_secrets(cmd),
                exit_code=int(proc.returncode),
                stdout=redact_secrets(proc.stdout or ""),
                stderr=redact_secrets(proc.stderr or ""),
            )
        except subprocess.TimeoutExpired as exc:
            return TerminalResult(
                command=redact_secrets(cmd),
                exit_code=124,
                stdout=redact_secrets(str(exc.stdout or "")),
                stderr=f"Command timed out after {timeout_s}s",
                timed_out=True,
            )

    def git_status(self) -> TerminalResult:
        self.guard.check_capability("git")
        return self.run_terminal("git status --short")

    def git_diff(self) -> TerminalResult:
        self.guard.check_capability("git")
        return self.run_terminal("git diff --stat")

    def validate_syntax(self, path: str | Path) -> tuple[bool, str]:
        safe = self.guard.resolve_safe_path(path, write=False)
        suffix = safe.suffix.lower()
        text = safe.read_text(encoding="utf-8", errors="replace")
        if suffix == ".py":
            try:
                ast.parse(text, filename=str(safe))
                return True, f"Python syntax OK: {safe.name}"
            except SyntaxError as exc:
                return False, f"SyntaxError in {safe.name}:{exc.lineno}: {exc.msg}"
        if suffix == ".json":
            try:
                json.loads(text)
                return True, f"JSON syntax OK: {safe.name}"
            except ValueError as exc:
                return False, f"JSON error in {safe.name}: {exc}"
        if suffix in {".js", ".mjs"}:
            res = self.run_terminal(f'node --check "{safe}"', timeout_s=15.0)
            return res.exit_code == 0, res.stderr or res.stdout or f"JS syntax checked: {safe.name}"
        return True, f"File readable ({len(text)} chars): {safe.name}"

    def run_tests(self, test_cmd: Optional[str] = None, timeout_s: float = 90.0) -> TestRunResult:
        if test_cmd:
            res = self.run_terminal(test_cmd, timeout_s=timeout_s)
        elif (self.root / "pytest.ini").exists() or (self.root / "pyproject.toml").exists() or any(self.root.glob("test_*.py")) or (self.root / "tests").exists():
            res = self.run_terminal(f'"{sys.executable}" -m pytest -q', timeout_s=timeout_s)
        elif (self.root / "package.json").exists():
            res = self.run_terminal("npm test", timeout_s=timeout_s)
        else:
            return TestRunResult(passed=False, exit_code=1, summary="No test runner detected", output="")

        combined = (res.stdout + "\n" + res.stderr).strip()
        summary = combined.splitlines()[-1] if combined else f"exit={res.exit_code}"
        return TestRunResult(passed=res.exit_code == 0, exit_code=res.exit_code, summary=summary, output=combined)

    @staticmethod
    def diagnose_runtime_error(output: str) -> dict[str, str]:
        """Extract structured error diagnosis from test/build/runtime output."""
        text = output or ""
        for kind in ("SyntaxError", "ModuleNotFoundError", "ImportError", "AssertionError", "TypeError", "NameError", "FileNotFoundError", "PermissionError", "TimeoutError"):
            m = re.search(rf"({kind}:[^\n]+)", text)
            if m:
                return {"kind": kind, "detail": m.group(1).strip()}
        return {"kind": "RuntimeError", "detail": text.strip().splitlines()[-1] if text.strip() else "unknown error"}
