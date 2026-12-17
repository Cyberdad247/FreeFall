"""Freefall autonomous execution engine."""
from freefall.engine.coding import CodingEngine, RepoDiscovery
from freefall.engine.computer_use import BrowserDiagnostics, DesktopObservationGuard, ObservationSnapshot
from freefall.engine.memory import WorkingMemory
from freefall.engine.planner import (
    Capability,
    HierarchicalPlanner,
    IntentAnalysis,
    analyze_intent,
    extract_requirements,
    resolve_task_workspace,
)
from freefall.engine.recovery import (
    ActionLoopDetector,
    FailureClass,
    RecoveryDecision,
    RecoveryEngine,
    classify_failure,
)
from freefall.engine.router import ModelCandidate, ModelResponse, ModelRouter, hydrate_env_keys
from freefall.engine.runner import DurableAgentRunner, RunOutcome
from freefall.engine.scheduler import DesktopControlLease, TaskManager, workspace_lock
from freefall.engine.security import (
    AuthorizationError,
    AuthorizationGuard,
    PermissionPolicy,
    detect_prompt_injection,
    redact_secrets,
    sanitize_untrusted_text,
)
from freefall.engine.state import (
    BUDGET_PROFILES,
    CheckpointRecord,
    ErrorRecord,
    InvalidStateTransitionError,
    SubtaskRecord,
    TaskBudget,
    TaskState,
    TaskStateStore,
    TaskStatus,
    VerificationEvidence,
    resolve_budget,
)
from freefall.engine.tools import TOOL_BY_NAME, TOOL_DEFINITIONS, ToolRegistry, format_tools_for_prompt
from freefall.engine.trace import ExecutionTracer
from freefall.engine.verifier import verify_requirements, verify_subtask, verify_task_completion

__all__ = [
    "ActionLoopDetector",
    "AuthorizationError",
    "AuthorizationGuard",
    "BUDGET_PROFILES",
    "BrowserDiagnostics",
    "Capability",
    "CheckpointRecord",
    "CodingEngine",
    "DesktopControlLease",
    "DesktopObservationGuard",
    "DurableAgentRunner",
    "ErrorRecord",
    "ExecutionTracer",
    "FailureClass",
    "HierarchicalPlanner",
    "IntentAnalysis",
    "InvalidStateTransitionError",
    "ModelCandidate",
    "ModelResponse",
    "ModelRouter",
    "ObservationSnapshot",
    "PermissionPolicy",
    "RecoveryDecision",
    "RecoveryEngine",
    "RepoDiscovery",
    "RunOutcome",
    "SubtaskRecord",
    "TOOL_BY_NAME",
    "TOOL_DEFINITIONS",
    "TaskBudget",
    "TaskManager",
    "TaskState",
    "TaskStateStore",
    "TaskStatus",
    "ToolRegistry",
    "VerificationEvidence",
    "WorkingMemory",
    "analyze_intent",
    "classify_failure",
    "detect_prompt_injection",
    "extract_requirements",
    "format_tools_for_prompt",
    "hydrate_env_keys",
    "redact_secrets",
    "resolve_budget",
    "resolve_task_workspace",
    "sanitize_untrusted_text",
    "verify_requirements",
    "verify_subtask",
    "verify_task_completion",
    "workspace_lock",
]
