"""Error classification, bounded exponential backoff, and loop/stagnation detection."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional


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
            r"\b(?:429|too many requests|timeout|timed out|connectionreset|connection aborted|temporarily unavailable|502|503|504|network interruption|econnreset)\b",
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
    """Classify a failure message/exit code into one of the six canonical classes."""
    msg = (error_msg or "").strip()
    for fc, pat in _CLASS_RULES:
        if pat.search(msg):
            return fc
    if exit_code is not None and exit_code != 0:
        return FailureClass.TOOL
    return FailureClass.PERMANENT


class ActionLoopDetector:
    """Detects repeated identical actions and lack of measurable progress."""

    def __init__(self, max_repeats: int = 3) -> None:
        self.max_repeats = max_repeats
        self._counts: dict[str, int] = {}

    def record(self, action_sig: str, outcome_sig: str) -> bool:
        """Record (action, outcome). Returns True if stuck in a repeat loop."""
        digest = hashlib.sha256(f"{action_sig}::{outcome_sig}".encode("utf-8")).hexdigest()[:16]
        self._counts[digest] = self._counts.get(digest, 0) + 1
        return self._counts[digest] >= self.max_repeats

    def reset(self) -> None:
        self._counts.clear()


class RecoveryEngine:
    """Bounded retry + backoff + dynamic replanning policy."""

    def __init__(self, max_retries: int = 3, base_backoff_s: float = 0.25, max_backoff_s: float = 4.0) -> None:
        self.max_retries = max_retries
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.loop_detector = ActionLoopDetector(max_repeats=3)

    def decide(
        self,
        error_msg: str,
        attempt: int,
        *,
        exit_code: Optional[int] = None,
        action_sig: str = "",
    ) -> RecoveryDecision:
        fc = classify_failure(error_msg, exit_code=exit_code)
        looped = bool(action_sig) and self.loop_detector.record(action_sig, error_msg[:120])

        if fc in (FailureClass.PERMISSION, FailureClass.PERMANENT):
            return RecoveryDecision(fc, should_retry=False, should_replan=False, backoff_s=0.0, strategy="abort")

        if looped or attempt >= self.max_retries:
            return RecoveryDecision(
                fc,
                should_retry=False,
                should_replan=fc in (FailureClass.ENVIRONMENTAL, FailureClass.TOOL, FailureClass.MODEL),
                backoff_s=0.0,
                strategy="replan_or_abort",
            )

        delay = min(self.max_backoff_s, self.base_backoff_s * (2 ** max(0, attempt - 1)))
        if fc == FailureClass.TRANSIENT:
            return RecoveryDecision(fc, should_retry=True, should_replan=False, backoff_s=delay, strategy="backoff_retry")
        if fc == FailureClass.MODEL:
            return RecoveryDecision(fc, should_retry=True, should_replan=True, backoff_s=delay, strategy="switch_model")
        if fc == FailureClass.ENVIRONMENTAL:
            return RecoveryDecision(fc, should_retry=True, should_replan=True, backoff_s=delay, strategy="repair_env_and_retry")
        # TOOL failure -> replan/repair before retry
        return RecoveryDecision(fc, should_retry=True, should_replan=True, backoff_s=delay, strategy="repair_and_retry")
