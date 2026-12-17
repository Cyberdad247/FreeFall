"""Independent completion verification (never trusts model self-claims)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from .coding import CodingEngine
from .state import SubtaskRecord, TaskState, VerificationEvidence


def verify_subtask(
    subtask: SubtaskRecord,
    result: dict[str, Any],
    coding: CodingEngine,
) -> VerificationEvidence:
    """Independently verify a subtask using actual filesystem, syntax, test, or tool evidence."""
    cap = subtask.capability
    if not result.get("ok", False):
        return VerificationEvidence(
            subtask_id=subtask.id,
            verified=False,
            method="execution_result",
            details=str(result.get("error") or "subtask returned non-ok result"),
        )

    # Verify files written/created actually exist on disk and pass syntax checks
    artifacts = list(subtask.artifacts) + list(result.get("artifacts", []))
    if cap in {"coding", "filesystem", "document", "data"} and artifacts:
        checked: list[str] = []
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
            checked.append(safe.name)
        return VerificationEvidence(
            subtask_id=subtask.id,
            verified=True,
            method="filesystem_and_syntax",
            details=f"Verified artifacts on disk: {', '.join(checked)}",
        )

    # Verify terminal / test / build commands via actual exit code 0
    if cap in {"terminal", "verification"} or subtask.action in {"run_tests", "run_terminal", "build"}:
        exit_code = result.get("exit_code")
        if exit_code is not None and int(exit_code) != 0:
            return VerificationEvidence(
                subtask.id,
                False,
                "exit_code",
                f"Command exited with non-zero code {exit_code}: {result.get('summary', '')}",
            )
        return VerificationEvidence(
            subtask.id,
            True,
            "exit_code_and_output",
            str(result.get("summary") or "Command exited with code 0"),
        )

    # Desktop / browser / research: require non-empty observed evidence
    evidence_str = str(result.get("evidence") or result.get("summary") or "").strip()
    if not evidence_str:
        return VerificationEvidence(
            subtask.id,
            False,
            "missing_evidence",
            "No observable evidence returned to confirm completion.",
        )
    return VerificationEvidence(
        subtask.id,
        True,
        "observed_tool_evidence",
        evidence_str[:240],
    )


def verify_task_completion(state: TaskState, coding: CodingEngine) -> tuple[bool, list[str]]:
    """Verify the entire task has completed all subtasks with independent evidence."""
    reasons: list[str] = []
    if state.cancelled:
        reasons.append("Task was cancelled by user.")
    if not state.plan:
        reasons.append("No execution plan was produced.")
    pending = [s.id for s in state.plan if s.status != "done"]
    if pending:
        reasons.append(f"Unfinished subtasks remain: {', '.join(pending)}")
    verified_ids = {ev.subtask_id for ev in state.verification_evidence if ev.verified}
    unverified = [s.id for s in state.plan if s.id not in verified_ids]
    if unverified:
        reasons.append(f"Subtasks lack independent verification: {', '.join(unverified)}")
    return (len(reasons) == 0), reasons
