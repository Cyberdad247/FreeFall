"""Validated 22-tool execution registry for Freefall's autonomous AI agent."""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .coding import CodingEngine, SKIP_DIRS
from .computer_use import BrowserDiagnostics
from .security import AuthorizationError, AuthorizationGuard, redact_secrets


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    capability: str
    description: str
    required_args: tuple[str, ...]
    optional_args: tuple[str, ...] = ()


TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition("list_directory", "filesystem", "List directory contents relative to workspace.", (), ("path",)),
    ToolDefinition("search_files", "filesystem", "Find files matching a glob pattern (e.g. '*.py').", (), ("pattern",)),
    ToolDefinition("search_code", "coding", "Search code across workspace files by regex pattern.", ("pattern",)),
    ToolDefinition("read_file", "filesystem", "Read file contents (with optional line range).", ("path",), ("start_line", "end_line")),
    ToolDefinition("write_file", "coding", "Create or overwrite a file in the authorized workspace.", ("path", "content")),
    ToolDefinition("apply_patch", "coding", "Edit an existing file via edits=[{target,replacement}] or target+replacement.", ("path",), ("edits", "target", "replacement")),
    ToolDefinition("create_directory", "filesystem", "Create a directory in the authorized workspace.", ("path",)),
    ToolDefinition("inspect_repository", "coding", "Discover languages, frameworks, files, AST symbols, and test/build commands.", ()),
    ToolDefinition("run_terminal", "terminal", "Run a shell command in the workspace.", ("command",), ("timeout_s",)),
    ToolDefinition("install_dependencies", "terminal", "Install project dependencies (pip/npm) when authorized.", (), ("packages",)),
    ToolDefinition("run_tests", "terminal", "Run the project's test suite or a specified test command.", (), ("test_cmd",)),
    ToolDefinition("run_build", "terminal", "Run the project build or multi-file syntax/type build check.", (), ("build_cmd",)),
    ToolDefinition("git_status", "git", "Show short git working tree status.", ()),
    ToolDefinition("git_diff", "git", "Show git diff statistics.", ()),
    ToolDefinition("start_server", "terminal", "Start a background dev server command and return pid_key.", ("command",)),
    ToolDefinition("inspect_server", "terminal", "Read captured stdout/stderr and running status for pid_key.", ("pid_key",)),
    ToolDefinition("stop_server", "terminal", "Terminate a background dev server by pid_key.", ("pid_key",)),
    ToolDefinition("browser_navigate", "browser", "Open/fetch a URL (local or authorized remote) and return status.", ("url",)),
    ToolDefinition("browser_inspect", "browser", "Fetch a URL and inspect HTTP status, HTML structure, and body snippet.", ("url",)),
    ToolDefinition("browser_test", "browser", "Verify a local or authorized URL responds HTTP 2xx and optionally contains expected text.", ("url",), ("check_text",)),
    ToolDefinition("request_clarification", "verification", "Pause task cleanly to ask user for required missing info or permission.", ("question",)),
    ToolDefinition("finish_task", "verification", "Submit final summary and request independent verification before completion.", ("summary",), ("acceptance_checks",)),
)

TOOL_BY_NAME: dict[str, ToolDefinition] = {t.name: t for t in TOOL_DEFINITIONS}


def format_tools_for_prompt() -> str:
    lines: list[str] = []
    for t in TOOL_DEFINITIONS:
        req = ", ".join(t.required_args)
        opt = ", ".join(f"{a}=?" for a in t.optional_args)
        sig = ", ".join(x for x in (req, opt) if x)
        lines.append(f"- {t.name}({sig}): {t.description}")
    return "\n".join(lines)


class ToolRegistry:
    """Validates tool names, arguments, and authorization before executing real operations."""

    def __init__(self, guard: AuthorizationGuard, coding: CodingEngine, custom_handlers: dict[str, Any] | None = None) -> None:
        self.guard = guard
        self.coding = coding
        self.custom_handlers = dict(custom_handlers or {})

    def execute(self, tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        tdef = TOOL_BY_NAME.get(tool_name)
        if tdef is None:
            return {"ok": False, "error": f"Unknown tool '{tool_name}'. Valid tools: {', '.join(sorted(TOOL_BY_NAME))}"}

        params = dict(args or {})
        missing = [k for k in tdef.required_args if k not in params or params[k] is None or params[k] == ""]
        if missing:
            return {"ok": False, "error": f"Tool '{tool_name}' missing required arguments: {', '.join(missing)}"}

        self.guard.check_capability(tdef.capability)

        if tool_name in self.custom_handlers:
            return self.custom_handlers[tool_name](params)

        if tool_name == "list_directory":
            entries = self.coding.list_dir(str(params.get("path", ".")))
            return {"ok": True, "entries": entries, "summary": f"Listed {len(entries)} entries"}

        if tool_name == "search_files":
            pattern = str(params.get("pattern", "*"))
            matches: list[str] = []
            for dirpath, dirnames, filenames in os.walk(self.coding.root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fn in filenames:
                    rel = str((Path(dirpath) / fn).relative_to(self.coding.root)).replace("\\", "/")
                    if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(fn, pattern):
                        matches.append(rel)
                        if len(matches) >= 200:
                            break
                if len(matches) >= 200:
                    break
            return {"ok": True, "files": matches, "summary": f"Matched {len(matches)} files for '{pattern}'"}

        if tool_name == "search_code":
            hits = self.coding.search_code(str(params["pattern"]))
            return {"ok": True, "matches": hits[:30], "summary": f"Found {len(hits)} code matches"}

        if tool_name == "read_file":
            content = self.coding.read_file(str(params["path"]))
            lines = content.splitlines()
            start = max(1, int(params.get("start_line", 1)))
            end = int(params.get("end_line", min(len(lines), start + 299)))
            sliced = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, min(len(lines), end) + 1))
            return {"ok": True, "path": str(params["path"]), "total_lines": len(lines), "content": sliced, "summary": f"Read lines {start}-{min(len(lines), end)} of {params['path']}"}

        if tool_name == "write_file":
            p = str(self.coding.write_file(str(params["path"]), str(params["content"])))
            ok, syn_msg = self.coding.validate_syntax(p)
            return {"ok": ok, "path": p, "artifacts": [p], "mutated": True, "syntax_ok": ok, "error": "" if ok else syn_msg, "summary": f"Wrote {params['path']} ({syn_msg})"}

        if tool_name == "apply_patch":
            path = str(params["path"])
            if params.get("edits"):
                edits = list(params["edits"])
            elif params.get("target") is not None and params.get("replacement") is not None:
                edits = [{"target": str(params["target"]), "replacement": str(params["replacement"])}]
            else:
                return {"ok": False, "error": "apply_patch requires either 'edits' or 'target'+'replacement'."}
            p = str(self.coding.apply_patch(path, edits))
            ok, syn_msg = self.coding.validate_syntax(p)
            return {"ok": ok, "path": p, "artifacts": [p], "mutated": True, "syntax_ok": ok, "error": "" if ok else syn_msg, "summary": f"Patched {path} ({syn_msg})"}

        if tool_name == "create_directory":
            safe = self.guard.resolve_safe_path(str(params["path"]), write=True)
            safe.mkdir(parents=True, exist_ok=True)
            return {"ok": True, "path": str(safe), "summary": f"Created directory {params['path']}"}

        if tool_name == "inspect_repository":
            disc = self.coding.discover_repository()
            idx = self.coding.index_codebase()
            return {"ok": True, "discovery": disc.__dict__, "files": idx.files[:120], "symbols": dict(list(idx.symbols.items())[:40]), "summary": f"Discovered {disc.file_count} files ({', '.join(disc.languages)})"}

        if tool_name == "run_terminal":
            res = self.coding.run_terminal(str(params["command"]), timeout_s=float(params.get("timeout_s", 120.0)))
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout[:4000], "stderr": res.stderr[:2000], "timed_out": res.timed_out, "summary": f"Terminal exit={res.exit_code}"}

        if tool_name == "install_dependencies":
            pkgs = params.get("packages")
            if isinstance(pkgs, str):
                pkgs = pkgs.split()
            res = self.coding.install_dependencies(packages=pkgs)
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout[:3000], "stderr": res.stderr[:2000], "summary": f"Install exit={res.exit_code}"}

        if tool_name == "run_tests":
            res = self.coding.run_tests(test_cmd=params.get("test_cmd"))
            return {"ok": res.passed, "exit_code": res.exit_code, "output": res.output[:4000], "summary": res.summary}

        if tool_name == "run_build":
            res = self.coding.run_build(build_cmd=params.get("build_cmd"))
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout[:3000], "stderr": res.stderr[:2000], "summary": f"Build exit={res.exit_code}"}

        if tool_name == "git_status":
            res = self.coding.git_status()
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout[:2000], "stderr": res.stderr[:1000], "summary": res.stdout or "clean"}

        if tool_name == "git_diff":
            res = self.coding.git_diff()
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout[:2000], "stderr": res.stderr[:1000], "summary": res.stdout or "no diff"}

        if tool_name == "start_server":
            info = self.coding.start_background_process(str(params["command"]))
            return {"ok": info["running"], **info, "summary": f"Started server {info['pid_key']} (pid={info['pid']})"}

        if tool_name == "inspect_server":
            info = self.coding.read_process_output(str(params["pid_key"]))
            return {"ok": True, **info, "summary": f"Server {info['pid_key']} running={info['running']}"}

        if tool_name == "stop_server":
            info = self.coding.stop_background_process(str(params["pid_key"]))
            return {"ok": info.get("stopped", False), **info, "summary": f"Stopped server {params['pid_key']}"}

        if tool_name in ("browser_navigate", "browser_inspect", "browser_test"):
            url = str(params["url"])
            res = BrowserDiagnostics.verify_local_http(url)
            check_text = str(params.get("check_text") or "")
            if tool_name == "browser_test" and check_text and res.get("ok"):
                import urllib.request
                with urllib.request.urlopen(url, timeout=5.0) as r:
                    body = r.read(16384).decode("utf-8", errors="replace")
                if check_text not in body:
                    return {"ok": False, "url": url, "error": f"Expected text '{check_text}' not found in HTTP response."}
            res["summary"] = redact_secrets(f"{tool_name} {url} status={res.get('status')} ok={res.get('ok')}")
            return res

        if tool_name == "request_clarification":
            return {"ok": True, "clarification_requested": True, "question": str(params["question"]), "summary": f"Clarification requested: {params['question']}"}

        if tool_name == "finish_task":
            return {"ok": True, "finish_requested": True, "summary": str(params["summary"]), "acceptance_checks": list(params.get("acceptance_checks") or [])}

        return {"ok": False, "error": f"Unhandled tool: {tool_name}"}
