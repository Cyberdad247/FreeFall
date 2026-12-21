"""Strict independent & requirement-based completion verification."""

from __future__ import annotations

import ast
import csv
import json
import re
from typing import Any

from .coding import CodingEngine
from .state import SubtaskRecord, TaskState, VerificationEvidence

_GENERIC_ONLY_SUMMARIES = frozenset({
    "ok",
    "done",
    "completed",
    "task completed",
    "task completed successfully",
    "success",
    "finished",
})


def verify_subtask(
    subtask: SubtaskRecord,
    result: dict[str, Any],
    coding: CodingEngine,
) -> VerificationEvidence:
    if not result.get("ok", False):
        return VerificationEvidence(
            subtask_id=subtask.id,
            verified=False,
            method="execution_result",
            details=str(result.get("error") or "subtask returned non-ok result"),
        )

    criteria = dict(subtask.acceptance_criteria or {})
    checked: list[str] = []

    target_file = criteria.get("file_exists") or criteria.get("non_empty_file")
    if target_file:
        try:
            safe = coding.guard.resolve_safe_path(target_file, write=False)
        except Exception as exc:
            return VerificationEvidence(subtask.id, False, "path_check", str(exc))
        if not safe.exists():
            return VerificationEvidence(subtask.id, False, "file_exists", f"Expected file missing: {target_file}")
        text = safe.read_text(encoding="utf-8", errors="replace")
        if criteria.get("non_empty_file") and not text.strip():
            return VerificationEvidence(subtask.id, False, "non_empty_file", f"File is empty: {target_file}")
        expected_sub = criteria.get("file_contains")
        if expected_sub and str(expected_sub) not in text:
            return VerificationEvidence(subtask.id, False, "file_contains", f"Expected content missing in {target_file}")
        ok, msg = coding.validate_syntax(safe)
        if not ok:
            return VerificationEvidence(subtask.id, False, "syntax_check", msg)
        if criteria.get("valid_json"):
            try:
                json.loads(text)
            except ValueError as exc:
                return VerificationEvidence(subtask.id, False, "valid_json", str(exc))
        if criteria.get("valid_csv"):
            rows = list(csv.reader(text.splitlines()))
            if len(rows) < 2:
                return VerificationEvidence(subtask.id, False, "valid_csv", "CSV must contain header and at least one row")
        checked.append(f"file:{safe.name}")

    artifacts = list(dict.fromkeys(list(subtask.artifacts) + list(result.get("artifacts", []))))
    if subtask.capability in {"coding", "filesystem", "document", "data"} and artifacts:
        for art in artifacts:
            try:
                safe = coding.guard.resolve_safe_path(art, write=False)
            except Exception as exc:
                return VerificationEvidence(subtask.id, False, "path_check", str(exc))
            if not safe.exists():
                return VerificationEvidence(subtask.id, False, "file_exists", f"Expected artifact missing: {art}")
            ok, msg = coding.validate_syntax(safe)
            if not ok:
                return VerificationEvidence(subtask.id, False, "syntax_check", msg)
            checked.append(f"artifact:{safe.name}")

    requires_exit = (
        "exit_code" in criteria
        or subtask.capability == "terminal"
        or subtask.action in {"run_tests", "run_terminal", "run_build", "build", "install_dependencies", "validate_syntax"}
    )
    if requires_exit:
        if "exit_code" not in result or result.get("exit_code") is None:
            return VerificationEvidence(subtask.id, False, "missing_exit_code", "Terminal/build/test step did not report an exit_code.")
        expected_rc = int(criteria.get("exit_code", 0))
        actual_rc = int(result["exit_code"])
        if actual_rc != expected_rc:
            return VerificationEvidence(subtask.id, False, "exit_code", f"Expected exit_code={expected_rc}, got {actual_rc}: {result.get('summary', '')}")
        checked.append(f"exit_code:{actual_rc}")

    if checked:
        return VerificationEvidence(
            subtask_id=subtask.id,
            verified=True,
            method="independent_criteria",
            details=f"Verified {', '.join(checked)}",
            criteria_checked=checked,
        )

    evidence_str = str(result.get("evidence") or result.get("summary") or "").strip()
    if not evidence_str or evidence_str.lower() in _GENERIC_ONLY_SUMMARIES:
        return VerificationEvidence(
            subtask.id,
            False,
            "insufficient_evidence",
            "Rejected generic completion claim without concrete observed evidence.",
        )
    if criteria.get("url_loaded") and not result.get("url"):
        return VerificationEvidence(subtask.id, False, "url_loaded", "Missing verified loaded URL.")
    if criteria.get("window_visible") and not result.get("window_title"):
        return VerificationEvidence(subtask.id, False, "window_visible", "Missing observed window_title.")

    return VerificationEvidence(
        subtask_id=subtask.id,
        verified=True,
        method="observed_tool_evidence",
        details=evidence_str[:240],
        criteria_checked=["observed_evidence"],
    )


_QA_INTENT_RE = re.compile(
    r"^\s*(?:explain|what\s+(?:is|are)|how\s+(?:does|do|to)|compare|describe|why\s+(?:does|is)|"
    r"show\s+(?:an?\s+)?example|give\s+(?:an?\s+)?example|"
    r"write\s+(?:an?\s+)?(?:example|snippet|function|algorithm)\b|demonstrate|walk\s+through)\b",
    re.I,
)
_WORKSPACE_WORK_RE = re.compile(
    r"\b(?:create|build|scaffold|implement\s+(?:a|the)\s+(?:app|project|server|website|api|cli|tool|tracker)|"
    r"fix\s+(?:the\s+)?(?:bug|issue|error|test)|edit|modify|update\s+(?:file|repo)|"
    r"project|repository|repo|codebase|application|app|website|server|database|pytest|unit\s+tests?)\b|"
    r"\.(?:py|js|ts|jsx|tsx|java|cpp|c|cs|go|rs|html|css|sql|json)\b",
    re.I,
)


def _is_pure_qa_coding_question(low: str) -> bool:
    no_edit = any(p in low for p in ("don't edit files", "do not edit files", "without editing files", "don't modify files", "do not modify files"))
    no_cmd = any(p in low for p in ("don't run commands", "do not run commands", "without running commands"))
    if no_edit or no_cmd:
        return True
    return bool(_QA_INTENT_RE.search(low) and not _WORKSPACE_WORK_RE.search(low))


_TRIVIAL_SHELL_RE = re.compile(
    r"^\s*(?:echo|pwd|ls|dir|cd|true|whoami|date|hostname|ver)\b",
    re.I,
)
_REAL_VERIFY_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|npm\s+test|npm\s+run\s+build|node\s+--test|cargo\s+(?:test|build)|"
    r"go\s+(?:test|build)|javac|java\b|gcc\b|g\+\+|dotnet\s+(?:test|build)|tsc\b|eslint\b|ruff\b|py_compile|make\b|python\b)\b",
    re.I,
)


def _is_substantive_verification_command(rec: dict[str, Any]) -> bool:
    if not rec.get("ok") or rec.get("exit_code") != 0:
        return False
    tool = rec.get("tool")
    if tool in ("run_tests", "run_build"):
        return True
    if tool == "run_terminal":
        cmd = str((rec.get("args_summary") or {}).get("command") or "")
        if not cmd or _TRIVIAL_SHELL_RE.search(cmd):
            return False
        return bool(_REAL_VERIFY_CMD_RE.search(cmd))
    return False


def verify_requirements(
    objective: str,
    coding: CodingEngine,
    executed_tools: list[dict[str, Any]],
    *,
    dirty_since_last_verification: bool = False,
    answer: str = "",
) -> tuple[bool, list[str], list[str]]:
    """Independently verify that a live AI coding session actually satisfies the user's requirements."""
    unmet: list[str] = []
    evidence: list[str] = []
    low = objective.lower()

    no_edit = any(p in low for p in ("don't edit files", "do not edit files", "without editing files", "don't modify files", "do not modify files"))
    no_cmd = any(p in low for p in ("don't run commands", "do not run commands", "without running commands"))
    mutating_used = [t["tool"] for t in executed_tools if t.get("tool") in ("write_file", "apply_patch", "create_directory", "install_dependencies")]

    if _is_pure_qa_coding_question(low) and (no_edit or no_cmd or not mutating_used):
        cmd_used = [t["tool"] for t in executed_tools if t.get("tool") in ("run_terminal", "run_tests", "run_build", "start_server")]
        if no_edit and mutating_used:
            unmet.append(f"Forbidden file edits executed: {', '.join(mutating_used)}")
        if no_cmd and cmd_used:
            unmet.append(f"Forbidden terminal/command tools executed: {', '.join(cmd_used)}")
        clean_ans = (answer or "").strip()
        if not clean_ans or clean_ans.lower() in _GENERIC_ONLY_SUMMARIES or len(clean_ans) < 25:
            unmet.append("Final user-facing answer is missing or only a generic placeholder.")
        else:
            evidence.append(f"Read-only technical answer provided ({len(clean_ans)} chars)")
        return len(unmet) == 0, unmet, evidence

    clean_ans = (answer or "").strip()
    if clean_ans and clean_ans.lower() in _GENERIC_ONLY_SUMMARIES:
        unmet.append("Final summary is generic; provide a meaningful user-facing answer summarizing verified results.")

    idx = coding.index_codebase()
    if not idx.files:
        unmet.append("No source or project files exist in the workspace.")
        return False, unmet, evidence

    # Check meaningful non-placeholder implementations across code files
    meaningful_code = False
    for rel in idx.files:
        p = coding.guard.resolve_safe_path(rel, write=False)
        text = p.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        ok, syn_msg = coding.validate_syntax(p)
        if not ok:
            unmet.append(f"Syntax/validation error in {rel}: {syn_msg}")
        elif len(text) >= 20 and "TODO: implement" not in text:
            if p.suffix.lower() == ".py":
                info = coding.inspect_ast(rel)
                if (info["symbols"] and "\n    pass\n" not in f"{text}\n") or len(text.splitlines()) >= 4:
                    meaningful_code = True
            elif len(text) >= 40:
                meaningful_code = True

    if not meaningful_code:
        unmet.append("Workspace contains no meaningful non-placeholder implementation.")

    if dirty_since_last_verification:
        unmet.append("Code was modified after the last test/build verification; run run_tests or run_build before finishing.")

    passed_tests = [t for t in executed_tools if _is_substantive_verification_command(t)]
    if not passed_tests and any(k in low for k in ("test", "pytest", "calculator", "build", "fix", "bug", "react", "full-stack", "fullstack", "app", "application", "solve", "website", "algorithm")):
        unmet.append("No passing run_tests, run_build, or substantive verification command (exit_code=0) has been observed yet.")
    elif passed_tests:
        evidence.append(f"{len(passed_tests)} passing test/build/command verification(s)")

    wants_browser_check = any(
        k in low for k in ("open it in chrome", "open in browser", "test in browser", "verify in browser", "playwright", "dom check")
    ) and any(k in low for k in ("react", "website", "frontend", "html", "web app", "full-stack", "fullstack", "http"))
    if wants_browser_check:
        browser_ok = [
            t for t in executed_tools
            if t.get("tool") in ("browser_test", "browser_inspect", "browser_navigate") and t.get("ok")
        ]
        if not browser_ok:
            unmet.append("Requested browser verification, but no passing browser_test/browser_inspect/browser_navigate check was observed.")
        else:
            evidence.append("Browser DOM/render verification passed")

    if any(k in low for k in ("react", "responsive", "frontend", "website", "portfolio")):
        has_web = any(f.endswith((".tsx", ".jsx", ".html", ".css", ".js")) for f in idx.files)
        if not has_web:
            unmet.append("Requested web/frontend implementation, but no HTML/CSS/JS/JSX/TSX files exist.")
        else:
            evidence.append("Frontend source files present & validated")

    if any(k in low for k in ("gui", "tkinter")):
        gui_ok = False
        for f in idx.files:
            if f.endswith(".py"):
                txt = coding.read_file(f).lower()
                if any(ui in txt for ui in ("tkinter", "pyqt", "pyside", "customtkinter", "ttk")):
                    gui_ok = True
                    break
        if not gui_ok:
            unmet.append("Requested Python GUI, but no GUI toolkit (tkinter/ttk/PyQt) implementation was found.")
        else:
            evidence.append("GUI implementation verified")

    if any(k in low for k in ("database", "sqlite", "persistence", "crud", "storage")) and "react" not in low:
        db_ok = any(
            any(k in coding.read_file(f).lower() for k in ("sqlite", "sql", "localstorage", "json", "db"))
            for f in idx.files if f.endswith((".py", ".js", ".ts", ".tsx", ".jsx", ".sql"))
        )
        if not db_ok:
            unmet.append("Requested persistent storage/database, but no persistence code was found.")
        else:
            evidence.append("Persistence implementation verified")

    if any(k in low for k in ("authentication", "auth", "login", "password")):
        auth_ok = any(
            any(k in coding.read_file(f).lower() for k in ("hash", "pbkdf2", "bcrypt", "token", "session", "password", "login"))
            for f in idx.files if f.endswith((".py", ".js", ".ts", ".tsx", ".jsx"))
        )
        if not auth_ok:
            unmet.append("Requested authentication, but no credential hashing/login validation code was found.")
        else:
            evidence.append("Authentication implementation verified")

    evidence.append(f"Indexed {len(idx.files)} valid files ({', '.join(idx.languages)})")
    return len(unmet) == 0, unmet, evidence


def verify_task_completion(state: TaskState, coding: CodingEngine) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if state.cancelled:
        reasons.append("Task was cancelled by user.")
    if not state.plan:
        reasons.append("No execution plan was produced.")
    pending = [s.id for s in state.plan if s.status != "done"]
    if pending:
        reasons.append(f"Unfinished subtasks remain: {', '.join(pending)}")
    verified_ids = {ev.subtask_id for ev in state.verification_evidence if ev.verified}
    unverified = [s.id for s in state.plan if s.status == "done" and s.id not in verified_ids]
    if unverified:
        reasons.append(f"Subtasks lack independent verification: {', '.join(unverified)}")

    for sub in state.plan:
        fpath = (sub.acceptance_criteria or {}).get("file_exists")
        if fpath:
            try:
                safe = coding.guard.resolve_safe_path(fpath, write=False)
                if not safe.exists():
                    reasons.append(f"Final check: expected file missing ({fpath})")
            except Exception as exc:
                reasons.append(f"Final check failed for {fpath}: {exc}")

    return len(reasons) == 0, reasons
