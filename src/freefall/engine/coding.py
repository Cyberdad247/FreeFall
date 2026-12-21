"""Autonomous software engineering execution engine (FS, AST/symbol index, git, builds, tests, process supervision)."""

from __future__ import annotations

import ast
import json
import os
from os import path
import re
import signal
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .security import AuthorizationGuard, redact_secrets


def _run_command(cmd, **kwargs):
    """Run a shell command and terminate its process tree on timeout."""
    stdin_text = kwargs.pop("input", None)
    timeout = kwargs.pop("timeout")
    kwargs.pop("capture_output", None)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_text is not None else None,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=os.name != "nt", **kwargs)
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        cleanup_error = ""
        try:
            if os.name == "nt":
                killed = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
                if killed.returncode != 0:
                    cleanup_error = "Process tree termination failed"
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, subprocess.TimeoutExpired) as error:
            cleanup_error = f"Process tree termination failed: {error}"
        try:
            proc.kill()
        except OSError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            stdout, stderr = exc.stdout, exc.stderr
            cleanup_error = "Process tree cleanup did not close the pipes"
        if cleanup_error:
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            stderr = (stderr or "") + "\n" + cleanup_error
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr) from exc
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "runs", "target", "dist", "build"})
CODE_EXTS = frozenset({
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs",
    ".rs", ".go", ".swift", ".sql", ".html", ".htm", ".css",
    ".json", ".toml", ".yaml", ".yml", ".md",
})

EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".java": "java",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp",
    ".cs": "csharp",
    ".rs": "rust",
    ".go": "go",
    ".swift": "swift",
    ".sql": "sql",
    ".html": "html", ".htm": "html",
    ".css": "css",
}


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
    imports: dict[str, list[str]] = field(default_factory=dict)
    languages: list[str] = field(default_factory=list)


@dataclass
class RepoDiscovery:
    root: str
    languages: list[str]
    frameworks: list[str]
    package_managers: list[str]
    test_commands: list[str]
    build_commands: list[str]
    file_count: int


@dataclass
class ManagedProcess:
    pid_key: str
    command: str
    proc: subprocess.Popen[str]
    output_lines: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


class CodingEngine:
    """Authorized direct filesystem, AST/repository intelligence, git, build, test, and process supervision."""

    def __init__(self, guard: AuthorizationGuard) -> None:
        self.guard = guard
        self.root = guard.workspace_root
        self._processes: dict[str, ManagedProcess] = {}

    def list_dir(self, path: str | Path = ".") -> list[dict[str, Any]]:
        safe = self.guard.resolve_safe_path(path, write=False)
        if not safe.is_dir():
            raise NotADirectoryError(f"{safe} is not a directory")
        entries: list[dict[str, Any]] = []
        for item in sorted(safe.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if item.name in SKIP_DIRS:
                continue
            entries.append({
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": item.stat().st_size if item.is_file() else 0,
            })
        return entries

    def index_codebase(self, max_files: int = 800) -> CodebaseIndex:
        self.guard.check_capability("coding")
        idx = CodebaseIndex(root=self.root)
        langs: set[str] = set()
        sym_re = re.compile(
            r"^\s*(?:public\s+|private\s+|async\s+)?(?:def|class|function|fn|func|struct|interface|enum|export\s+(?:function|class|const))\s+([A-Za-z_][A-Za-z0-9_]*)"
        )
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                p = Path(dirpath) / fn
                ext = p.suffix.lower()
                if ext not in CODE_EXTS:
                    continue
                if ext in EXT_TO_LANG:
                    langs.add(EXT_TO_LANG[ext])
                rel = str(p.relative_to(self.root)).replace("\\", "/")
                idx.files.append(rel)
                if ext == ".py":
                    info = self._inspect_python_ast_safe(p)
                    if info["symbols"]:
                        idx.symbols[rel] = info["symbols"]
                    if info["imports"]:
                        idx.imports[rel] = info["imports"]
                elif ext in {".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".java", ".cs", ".cpp", ".c", ".swift"}:
                    try:
                        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[:300]
                        found = [m.group(1) for line in lines if (m := sym_re.match(line))]
                        if found:
                            idx.symbols[rel] = found
                    except OSError:
                        pass
                if len(idx.files) >= max_files:
                    idx.languages = sorted(langs)
                    return idx
        idx.languages = sorted(langs)
        return idx

    @staticmethod
    def _inspect_python_ast_safe(path: Path) -> dict[str, list[str]]:
        symbols: list[str] = []
        imports: list[str] = []
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    symbols.append(node.name)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        imports.append(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
        except Exception:
            pass
        return {"symbols": symbols, "imports": sorted(set(imports))}

    def inspect_ast(self, path: str | Path) -> dict[str, Any]:
        safe = self.guard.resolve_safe_path(path, write=False)
        if safe.suffix.lower() != ".py":
            return {"file": safe.name, "symbols": [], "imports": []}
        info = self._inspect_python_ast_safe(safe)
        return {"file": safe.name, **info}

    def discover_repository(self) -> RepoDiscovery:
        idx = self.index_codebase()
        pkg_managers: list[str] = []
        frameworks: list[str] = []
        test_cmds: list[str] = []
        build_cmds: list[str] = []

        if (self.root / "pyproject.toml").exists() or (self.root / "requirements.txt").exists() or "python" in idx.languages:
            pkg_managers.append("pip/uv")
            if (self.root / "pytest.ini").exists() or (self.root / "pyproject.toml").exists() or any("test_" in f for f in idx.files):
                test_cmds.append(f'"{sys.executable}" -m pytest -q')
        if (self.root / "package.json").exists():
            pkg_managers.append("npm")
            try:
                pkg = json.loads((self.root / "package.json").read_text(encoding="utf-8"))
                scripts = pkg.get("scripts", {})
                if "test" in scripts:
                    test_cmds.append("npm test")
                if "build" in scripts:
                    build_cmds.append("npm run build")
                deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
                for fw in ("react", "next", "vue", "express", "fastapi", "vite", "tailwindcss"):
                    if fw in deps:
                        frameworks.append(fw)
            except Exception:
                pass
        if (self.root / "Cargo.toml").exists():
            pkg_managers.append("cargo")
            test_cmds.append("cargo test")
            build_cmds.append("cargo build")
        if (self.root / "go.mod").exists():
            pkg_managers.append("go")
            test_cmds.append("go test ./...")
            build_cmds.append("go build ./...")
        if any(f.endswith(".html") for f in idx.files):
            frameworks.append("html/css")

        return RepoDiscovery(
            root=str(self.root),
            languages=idx.languages,
            frameworks=sorted(set(frameworks)),
            package_managers=pkg_managers,
            test_commands=test_cmds,
            build_commands=build_cmds,
            file_count=len(idx.files),
        )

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
    def _invalidate_python_cache(self, path: Path) -> None:
        """Remove generated bytecode for an edited Python source."""
        if path.suffix.lower() != ".py":
            return
        cache_dir = self.guard.resolve_safe_path(path.parent / "__pycache__", write=True)
        if not cache_dir.is_dir():
            return
        pattern = re.compile(re.escape(path.stem) + r"\.[^.]+(?:\.opt-[^.]+)?\.pyc")
        for cached in cache_dir.iterdir():
            if pattern.fullmatch(cached.name) and not cached.is_dir():
                cached.unlink(missing_ok=True)

    def read_file(self, path: str | Path) -> str:
        safe = self.guard.resolve_safe_path(path, write=False)
        return safe.read_text(encoding="utf-8", errors="replace")

    def write_file(self, path: str | Path, content: str) -> Path:
        safe = self.guard.resolve_safe_path(path, write=True)
        safe.parent.mkdir(parents=True, exist_ok=True)
        safe.write_text(content, encoding="utf-8")
        self._invalidate_python_cache(safe)

        return safe

    def append_file(self, path: str | Path, content: str) -> Path:
        """Append content chunk to an existing (or new) file in the workspace."""
        safe = self.guard.resolve_safe_path(path, write=True)
        safe.parent.mkdir(parents=True, exist_ok=True)
        with safe.open("a", encoding="utf-8") as fh:
            fh.write(content)
        self._invalidate_python_cache(safe)
        return safe

    def edit_file(self, path: str | Path, target: str, replacement: str) -> Path:
        safe = self.guard.resolve_safe_path(path, write=True)
        text = safe.read_text(encoding="utf-8")
        if target not in text:
            raise ValueError(f"Target snippet not found in {safe.name}")
        safe.write_text(text.replace(target, replacement, 1), encoding="utf-8")
        self._invalidate_python_cache(safe)
        return safe

    def apply_patch(self, path: str | Path, edits: list[dict[str, str]]) -> Path:
        safe = self.guard.resolve_safe_path(path, write=True)
        text = safe.read_text(encoding="utf-8")
        for edit in edits:
            t = edit["target"]
            r = edit["replacement"]
            if t not in text:
                raise ValueError(f"Patch target not found in {safe.name}: {t[:60]}")
            text = text.replace(t, r, 1)
        safe.write_text(text, encoding="utf-8")
        self._invalidate_python_cache(safe)
        return safe

    def run_terminal(self, command: str, timeout_s: float = 120.0, stdin_text: str | None = None) -> TerminalResult:
        cmd = self.guard.check_terminal_command(command)
        # Avoid Windows Microsoft Store stub 'python.exe' when bare python/python3/pytest is invoked
        if re.match(r"^(?:python3?|py)\s+", cmd):
            cmd = re.sub(r"^(?:python3?|py)\s+", lambda _m: f'"{sys.executable}" ', cmd, count=1)
        elif re.match(r"^pytest(?:\s+|$)", cmd):
            cmd = re.sub(r"^pytest(?:\s+|$)", lambda _m: f'"{sys.executable}" -m pytest ', cmd, count=1).strip()
        try:
            proc = _run_command(
                cmd,
                cwd=str(self.root),
                env=self.guard.sanitized_env(),
                shell=True,
                input=stdin_text,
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
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return TerminalResult(
                command=redact_secrets(cmd),
                exit_code=124,
                stdout=redact_secrets(stdout),
                stderr=redact_secrets((stderr + "\n" if stderr else "") + f"Command timed out after {timeout_s}s"),
                timed_out=True,
            )

    def start_background_process(self, command: str) -> dict[str, Any]:
        cmd = self.guard.check_terminal_command(command)
        if re.match(r"^(?:python3?|py)\s+", cmd):
            cmd = re.sub(r"^(?:python3?|py)\s+", lambda _m: f'"{sys.executable}" ', cmd, count=1)
        pid_key = f"proc_{uuid.uuid4().hex[:8]}"
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.root),
            env=self.guard.sanitized_env(),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=os.name != "nt",
        )
        mp = ManagedProcess(pid_key=pid_key, command=redact_secrets(cmd), proc=proc)
        self._processes[pid_key] = mp

        def _pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                with mp.lock:
                    mp.output_lines.append(redact_secrets(line.rstrip("\r\n")))
                    if len(mp.output_lines) > 500:
                        mp.output_lines = mp.output_lines[-500:]

        threading.Thread(target=_pump, daemon=True).start()
        return {"pid_key": pid_key, "pid": proc.pid, "running": proc.poll() is None}

    def read_process_output(self, pid_key: str) -> dict[str, Any]:
        mp = self._processes.get(pid_key)
        if mp is None:
            raise ValueError(f"Unknown process {pid_key}")
        with mp.lock:
            lines = list(mp.output_lines)
        rc = mp.proc.poll()
        return {"pid_key": pid_key, "running": rc is None, "exit_code": rc, "output": "\n".join(lines)}

    def stop_background_process(self, pid_key: str) -> dict[str, Any]:
        mp = self._processes.get(pid_key)
        if mp is None:
            return {"stopped": False, "reason": "not_found"}
        if mp.proc.poll() is None:
            try:
                if os.name == "nt":
                    killed = subprocess.run(["taskkill", "/PID", str(mp.proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
                    if killed.returncode != 0:
                        return {"stopped": False, "reason": "tree_termination_failed"}
                else:
                    os.killpg(mp.proc.pid, signal.SIGKILL)
                mp.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as error:
                return {"stopped": False, "reason": f"tree_termination_failed: {error}"}
        self._processes.pop(pid_key, None)
        return {"stopped": True, "exit_code": mp.proc.poll()}

    def cleanup_processes(self) -> None:
        for k in list(self._processes.keys()):
            self.stop_background_process(k)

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
        if suffix in {".js", ".mjs", ".ts", ".tsx", ".jsx", ".css"}:
            if shutil.which("node") and suffix in {".js", ".mjs"}:
                res = self.run_terminal(f'node --check "{safe}"', timeout_s=15.0)
                if res.exit_code != 0:
                    return False, res.stderr or res.stdout or f"JS syntax error: {safe.name}"
                return True, "JS syntax OK: " + safe.name
            if text.count("{") != text.count("}") or text.count("(") != text.count(")"):
                return False, f"Unbalanced braces/parens (possible truncated file): {safe.name}"
            return True, f"Syntax & balance OK: {safe.name}"
        if suffix in {".html", ".htm"}:
            has_tag = "<html" in text.lower() or "<!doctype" in text.lower() or "<body" in text.lower()
            return has_tag, f"HTML structure {'OK' if has_tag else 'missing root tags'}: {safe.name}"
        return True, f"File readable ({len(text)} chars): {safe.name}"

    def install_dependencies(self, packages: list[str] | None = None, timeout_s: float = 180.0) -> TerminalResult:
        self.guard.check_capability("terminal")
        if packages:
            safe_pkgs = [p for p in packages if re.match(r"^[A-Za-z0-9_.\-\[\]=<>!]+$", p)]
            if not safe_pkgs:
                raise ValueError("No valid package names provided")
            return self.run_terminal(f'"{sys.executable}" -m pip install ' + " ".join(safe_pkgs), timeout_s=timeout_s)
        if (self.root / "requirements.txt").exists():
            return self.run_terminal(f'"{sys.executable}" -m pip install -r requirements.txt', timeout_s=timeout_s)
        if (self.root / "package.json").exists():
            return self.run_terminal("npm install", timeout_s=timeout_s)
        return TerminalResult(command="noop", exit_code=0, stdout="No dependency manifest found", stderr="")

    def run_build(self, build_cmd: Optional[str] = None, timeout_s: float = 180.0) -> TerminalResult:
        if build_cmd:
            return self.run_terminal(build_cmd, timeout_s=timeout_s)
        disc = self.discover_repository()
        if disc.build_commands:
            return self.run_terminal(disc.build_commands[0], timeout_s=timeout_s)
        # Validate syntax of all Python/JSON/HTML files as deterministic build check
        idx = self.index_codebase()
        for rel in idx.files:
            ok, msg = self.validate_syntax(rel)
            if not ok:
                return TerminalResult(command="syntax_build_check", exit_code=1, stdout="", stderr=msg)
        return TerminalResult(command="syntax_build_check", exit_code=0, stdout=f"Validated {len(idx.files)} files", stderr="")

    def run_tests(self, test_cmd: Optional[str] = None, timeout_s: float = 180.0) -> TestRunResult:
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
        """Extract structured error diagnosis and suggested repair from test/build/runtime output."""
        text = output or ""
        file_m = re.search(r'File "([^"]+)", line (\d+)', text)
        mod_m = re.search(r"No module named ['\"]([^'\"]+)['\"]", text)
        for kind in (
            "SyntaxError",
            "IndentationError",
            "ModuleNotFoundError",
            "ImportError",
            "AssertionError",
            "TypeError",
            "NameError",
            "FileNotFoundError",
            "PermissionError",
            "TimeoutError",
        ):
            m = re.search(rf"({kind}:[^\n]+)", text)
            if m:
                return {
                    "kind": kind,
                    "detail": m.group(1).strip(),
                    "file": file_m.group(1) if file_m else "",
                    "line": file_m.group(2) if file_m else "",
                    "missing_module": mod_m.group(1) if mod_m else "",
                }
        return {
            "kind": "RuntimeError",
            "detail": text.strip().splitlines()[-1] if text.strip() else "unknown error",
            "file": file_m.group(1) if file_m else "",
            "line": file_m.group(2) if file_m else "",
            "missing_module": "",
        }
