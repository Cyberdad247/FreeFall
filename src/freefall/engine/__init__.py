"""Freefall autonomous execution engine."""
from freefall.engine.coding import CodingEngine
from freefall.engine.planner import Capability, HierarchicalPlanner
from freefall.engine.recovery import (
    ActionLoopDetector,
    FailureClass,
    RecoveryDecision,
    RecoveryEngine,
    classify_failure,
)
from freefall.engine.runner import DurableAgentRunner, RunOutcome
from freefall.engine.security import (
    AuthorizationError,
    AuthorizationGuard,
    PermissionPolicy,
    detect_prompt_injection,
    redact_secrets,
    sanitize_untrusted_text,
)
from freefall.engine.state import (
    CheckpointRecord,
    ErrorRecord,
    SubtaskRecord,
    TaskState,
    TaskStateStore,
    TaskStatus,
    VerificationEvidence,
)
from freefall.engine.trace import ExecutionTracer
from freefall.engine.verifier import verify_subtask, verify_task_completion

__all__ = [
    "ActionLoopDetector",
    "AuthorizationError",
    "AuthorizationGuard",
    "Capability",
    "CheckpointRecord",
    "CodingEngine",
    "DurableAgentRunner",
    "ErrorRecord",
    "ExecutionTracer",
    "FailureClass",
    "HierarchicalPlanner",
    "PermissionPolicy",
    "RecoveryDecision",
    "RecoveryEngine",
    "RunOutcome",
    "SubtaskRecord",
    "TaskState",
    "TaskStateStore",
    "TaskStatus",
    "VerificationEvidence",
    "classify_failure",
    "detect_prompt_injection",
    "redact_secrets",
    "sanitize_untrusted_text",
    "verify_subtask",
    "verify_task_completion",
]
