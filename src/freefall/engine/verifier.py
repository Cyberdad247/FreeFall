"""Strict independent completion verification (never trusts bare model self-claims)."""

from __future__ import annotations

import csv
import json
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
    """Independently verify a subtask using actual disk state, syntax, exit codes, and acceptance criteria."""
    if not result.get("ok", False):
        return VerificationEvidence(
            subtask_id=subtask.id,
            verified=False,
            method="execution_result",
            details=str(result.get("error") or "subtask returned non-ok result"),
        )

    criteria = dict(subtask.acceptance_criteria or {})
    checked: list[str] = []

    # 1. Enforce explicit file_exists / non_empty_file / file_contains / format criteria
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

    # 2. Verify any returned/declared artifacts exist on disk and pass syntax checks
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

    # 3. Terminal / build / test commands MUST provide explicit exit_code == 0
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
            return VerificationEvidence(
                subtask.id,
                False,
                "exit_code",
                f"Expected exit_code={expected_rc}, got {actual_rc}: {result.get('summary', '')}",
            )
        checked.append(f"exit_code:{actual_rc}")

    if checked:
        return VerificationEvidence(
            subtask_id=subtask.id,
            verified=True,
            method="independent_criteria",
            details=f"Verified {', '.join(checked)}",
            criteria_checked=checked,
        )

    # 4. Desktop / browser / research / recovery: require concrete observed evidence, reject generic claims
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


def verify_task_completion(state: TaskState, coding: CodingEngine) -> tuple[bool, list[str]]:
    """Verify the entire task has completed all subtasks with independent evidence and met objective criteria."""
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

    # Re-verify any declared file_exists acceptance criteria on disk at final completion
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
