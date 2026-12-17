"""Intelligent error classification, task-scoped loop detection, and corrective recovery strategies."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class FailureClass(str, Enum):
    TRANSIENT = "transient"
    ENVIRONMENTAL = "environmental"
    PERMISSION = "permission"
    MODEL = "model"
    TOOL = "tool"
    PERMANENT = "permanent"


@dataclass(frozen=True)
class RecoveryDecision:
    failure_class: FailureClass
    should_retry: bool
    should_replan: bool
    backoff_s: float
    strategy: str
    corrective_action: str = ""
    corrective_params: dict[str, Any] = field(default_factory=dict)


_CLASS_RULES: tuple[tuple[FailureClass, re.Pattern[str]], ...] = (
    (
        FailureClass.PERMISSION,
        re.compile(
            r"\b(?:permissionerror|permission denied|access is denied|unauthorized|forbidden|authorizationerror|blocked dangerous|escapes authorized workspace)\b",
            re.IGNORECASE,
        ),
    ),
    (
        FailureClass.TRANSIENT,
        re.compile(
            r"\b(?:429|too many requests|timeout|timed out|connectionreset|connectionerror|connection aborted|temporarily unavailable|502|503|504|network interruption|econnreset)\b",
            re.IGNORECASE,
        ),
    ),
    (
        FailureClass.MODEL,
        re.compile(
            r"\b(?:402|insufficient balance|no credits remaining|providererror|malformed|invalid json|no valid command|step_done returned no verdict|model error)\b",
            re.IGNORECASE,
        ),
    ),
    (
        FailureClass.ENVIRONMENTAL,
        re.compile(
            r"\b(?:modulenotfounderror|no module named|importerror|filenotfounderror|enoent|not recognized as an internal|command not found|address already in use|port in use|stale screenshot)\b",
            re.IGNORECASE,
        ),
    ),
    (
        FailureClass.TOOL,
        re.compile(
            r"\b(?:syntaxerror|indentationerror|typeerror|valueerror|assertionerror|build failed|compilation failed|toolerror|invalid coordinate)\b",
            re.IGNORECASE,
        ),
    ),
)


def classify_failure(error_msg: str, exit_code: Optional[int] = None) -> FailureClass:
    msg = (error_msg or "").strip()
    for fc, pat in _CLASS_RULES:
        if pat.search(msg):
            return fc
    if exit_code is not None and exit_code != 0:
        return FailureClass.TOOL
    return FailureClass.PERMANENT


class ActionLoopDetector:
    """Task-scoped detector using meaningful parameter values and observed outcomes."""

    def __init__(self, max_repeats: int = 3) -> None:
        self.max_repeats = max_repeats
        self._counts: dict[str, int] = {}

    @staticmethod
    def build_signature(task_id: str, action: str, params: dict[str, Any] | None = None) -> str:
        raw = json.dumps({"action": action, "params": params or {}}, sort_keys=True, default=str)
        return f"{task_id}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"

    def record(self, action_sig: str, outcome_sig: str) -> bool:
        digest = hashlib.sha256(f"{action_sig}::{outcome_sig}".encode("utf-8")).hexdigest()[:20]
        self._counts[digest] = self._counts.get(digest, 0) + 1
        return self._counts[digest] >= self.max_repeats

    def reset(self, task_id: str | None = None) -> None:
        if task_id is None:
            self._counts.clear()


class RecoveryEngine:
    """Prescribes concrete corrective actions rather than blindly retrying unchanged operations."""

    def __init__(self, max_retries: int = 3, base_backoff_s: float = 0.25, max_backoff_s: float = 4.0) -> None:
        self.max_retries = max_retries
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.loops = ActionLoopDetector(max_repeats=max_retries)

    def decide(
        self,
        error_msg: str,
        attempt: int,
        exit_code: Optional[int] = None,
        action_sig: str = "",
    ) -> RecoveryDecision:
        fc = classify_failure(error_msg, exit_code=exit_code)

        if action_sig and self.loops.record(action_sig, error_msg[:160]):
            return RecoveryDecision(
                failure_class=fc,
                should_retry=False,
                should_replan=fc not in (FailureClass.PERMISSION, FailureClass.PERMANENT),
                backoff_s=0.0,
                strategy="loop_detected_replan_or_abort",
                corrective_action="diagnose_runtime_error" if fc in (FailureClass.TOOL, FailureClass.ENVIRONMENTAL) else "",
            )

        if fc == FailureClass.PERMISSION:
            return RecoveryDecision(fc, False, False, 0.0, "fail_closed_permission", corrective_action="request_permission")
        if fc == FailureClass.PERMANENT:
            return RecoveryDecision(fc, False, False, 0.0, "abort_permanent")

        if fc == FailureClass.TRANSIENT:
            if attempt < self.max_retries:
                delay = min(self.max_backoff_s, self.base_backoff_s * (2 ** max(0, attempt - 1)))
                return RecoveryDecision(fc, True, False, delay, "bounded_exponential_backoff")
            return RecoveryDecision(fc, False, True, 0.0, "replan_after_transient_exhaustion", corrective_action="refresh_environment")

        if fc == FailureClass.MODEL:
            if attempt < 2:
                return RecoveryDecision(fc, True, False, self.base_backoff_s, "model_fallback_switch", corrective_action="switch_model_fallback")
            return RecoveryDecision(fc, False, True, 0.0, "replan_with_alternate_model", corrective_action="switch_model_fallback")

        # ENVIRONMENTAL / TOOL: prescribe concrete corrective actions
        mod_m = re.search(r"No module named ['\"]([^'\"]+)['\"]", error_msg)
        if mod_m and attempt >= 2:
            return RecoveryDecision(
                failure_class=fc,
                should_retry=False,
                should_replan=True,
                backoff_s=0.0,
                strategy="install_missing_dependency",
                corrective_action="install_dependencies",
                corrective_params={"packages": [mod_m.group(1)]},
            )
        if "stale screenshot" in error_msg.lower() or "invalid coordinate" in error_msg.lower():
            return RecoveryDecision(
                failure_class=fc,
                should_retry=False,
                should_replan=True,
                backoff_s=0.0,
                strategy="refresh_observation_before_retry",
                corrective_action="refresh_environment",
                corrective_params={"reason": "stale_observation"},
            )
        if fc in (FailureClass.ENVIRONMENTAL, FailureClass.TOOL):
            if attempt < 2:
                return RecoveryDecision(
                    failure_class=fc,
                    should_retry=True,
                    should_replan=False,
                    backoff_s=self.base_backoff_s,
                    strategy="retry_with_diagnosis",
                )
            return RecoveryDecision(
                failure_class=fc,
                should_retry=False,
                should_replan=True,
                backoff_s=0.0,
                strategy="diagnose_and_replan",
                corrective_action="diagnose_runtime_error",
                corrective_params={"output": error_msg[:1000]},
            )
        return RecoveryDecision(fc, False, False, 0.0, "abort_unrecoverable")
