"""Persistent task state, 18-state lifecycle machine, task budgets, worker leases, and operation journal."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Optional

from .security import redact_secrets


class InvalidStateTransitionError(ValueError):
    """Raised when an illegal task state transition is attempted."""


class TaskStatus(str, Enum):
    QUEUED = "queued"
    UNDERSTANDING = "understanding"
    PLANNING = "planning"
    RUNNING = "running"
    OBSERVING = "observing"
    VERIFYING = "verifying"
    RECOVERING = "recovering"
    REPLANNING = "replanning"
    WAITING_FOR_TOOL = "waiting_for_tool"
    WAITING_FOR_USER = "waiting_for_user"
    WAITING_FOR_PERMISSION = "waiting_for_permission"
    PAUSED = "paused"
    RESUMABLE = "resumable"
    INCOMPLETE = "incomplete"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    # Backward-compatible aliases
    PENDING = "queued"
    WAITING_INPUT = "waiting_for_user"


TERMINAL_STATUSES = frozenset({
    TaskStatus.COMPLETED.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELLED.value,
    TaskStatus.BLOCKED.value,
})

RESUMABLE_STATUSES = frozenset({
    TaskStatus.QUEUED.value,
    TaskStatus.UNDERSTANDING.value,
    TaskStatus.PLANNING.value,
    TaskStatus.RUNNING.value,
    TaskStatus.OBSERVING.value,
    TaskStatus.VERIFYING.value,
    TaskStatus.RECOVERING.value,
    TaskStatus.REPLANNING.value,
    TaskStatus.WAITING_FOR_TOOL.value,
    TaskStatus.WAITING_FOR_USER.value,
    TaskStatus.WAITING_FOR_PERMISSION.value,
    TaskStatus.PAUSED.value,
    TaskStatus.RESUMABLE.value,
    TaskStatus.INCOMPLETE.value,
})

_NON_TERMINAL = set(RESUMABLE_STATUSES)
VALID_TRANSITIONS: dict[str, set[str]] = {
    s: (_NON_TERMINAL | set(TERMINAL_STATUSES)) for s in RESUMABLE_STATUSES
}
# Terminal states can only stay terminal or explicitly reopen via RESUMABLE on user/admin resume
for _ts in TERMINAL_STATUSES:
    VALID_TRANSITIONS[_ts] = {_ts, TaskStatus.RESUMABLE.value}


@dataclass
class TaskBudget:
    """Task-aware resource & execution budget (replaces rigid 300s / 100-step caps)."""

    profile: str = "medium"
    max_wall_seconds: float = 1800.0
    max_iterations: int = 400
    max_model_turns: int = 60
    max_tool_timeout_s: float = 180.0
    checkpoint_on_budget: bool = True


BUDGET_PROFILES: dict[str, TaskBudget] = {
    "interactive": TaskBudget("interactive", max_wall_seconds=180.0, max_iterations=60, max_model_turns=20, max_tool_timeout_s=45.0),
    "medium": TaskBudget("medium", max_wall_seconds=1800.0, max_iterations=400, max_model_turns=60, max_tool_timeout_s=180.0),
    "extended_coding": TaskBudget("extended_coding", max_wall_seconds=3600.0, max_iterations=800, max_model_turns=120, max_tool_timeout_s=300.0),
    "long_build": TaskBudget("long_build", max_wall_seconds=5400.0, max_iterations=1000, max_model_turns=150, max_tool_timeout_s=600.0),
    "background": TaskBudget("background", max_wall_seconds=7200.0, max_iterations=1200, max_model_turns=180, max_tool_timeout_s=600.0),
    "multi_hour": TaskBudget("multi_hour", max_wall_seconds=14400.0, max_iterations=2000, max_model_turns=300, max_tool_timeout_s=900.0),
}


def resolve_budget(profile: str = "medium") -> TaskBudget:
    base = BUDGET_PROFILES.get(profile, BUDGET_PROFILES["medium"])
    return TaskBudget(
        profile=base.profile,
        max_wall_seconds=base.max_wall_seconds,
        max_iterations=base.max_iterations,
        max_model_turns=base.max_model_turns,
        max_tool_timeout_s=base.max_tool_timeout_s,
        checkpoint_on_budget=base.checkpoint_on_budget,
    )


@dataclass
class SubtaskRecord:
    id: str
    title: str
    capability: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    expected_outcome: str = ""
    acceptance_criteria: dict[str, Any] = field(default_factory=dict)
    idempotent: bool = True
    idempotency_key: str = ""
    status: str = "pending"  # pending | running | done | failed | skipped
    attempts: int = 0
    result_summary: str = ""
    artifacts: list[str] = field(default_factory=list)
    # Extended schema fields
    objective: str = ""
    tool: str = ""
    risk_classification: str = "low"  # low | medium | high | irreversible
    permission_requirements: list[str] = field(default_factory=list)
    retry_policy: dict[str, Any] = field(default_factory=lambda: {"max_retries": 3, "backoff_s": 0.2})
    idempotency_policy: str = "safe_retry"  # safe_retry | once_only | reconcile_external
    verification_evidence: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.objective:
            self.objective = self.title
        if not self.tool:
            self.tool = self.action
        if not self.idempotent and self.idempotency_policy == "safe_retry":
            self.idempotency_policy = "once_only"


@dataclass
class ErrorRecord:
    timestamp: float
    subtask_id: str
    failure_class: str
    message: str
    recovered: bool = False
    strategy: str = ""


@dataclass
class VerificationEvidence:
    subtask_id: str
    verified: bool
    method: str
    details: str
    timestamp: float = field(default_factory=time.time)
    criteria_checked: list[str] = field(default_factory=list)


@dataclass
class CheckpointRecord:
    seq: int
    timestamp: float
    completed_ids: list[str]
    pending_ids: list[str]
    env_snapshot: dict[str, Any] = field(default_factory=dict)
    note: str = ""


@dataclass
class TaskState:
    task_id: str
    user_id: str
    session_id: str
    objective: str
    status: str = TaskStatus.QUEUED.value
    plan: list[SubtaskRecord] = field(default_factory=list)
    completed_subtasks: list[str] = field(default_factory=list)
    pending_subtasks: list[str] = field(default_factory=list)
    tool_results: dict[str, Any] = field(default_factory=dict)
    environment_state: dict[str, Any] = field(default_factory=dict)
    errors: list[ErrorRecord] = field(default_factory=list)
    retry_counts: dict[str, int] = field(default_factory=dict)
    verification_evidence: list[VerificationEvidence] = field(default_factory=list)
    checkpoints: list[CheckpointRecord] = field(default_factory=list)
    permission_boundaries: dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False
    termination_reason: str = ""
    termination_explanation: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    task_version: int = 1
    generation_id: int = 1
    worker_lease: str = ""
    heartbeat_at: float = field(default_factory=time.time)
    budget: dict[str, Any] = field(default_factory=lambda: asdict(resolve_budget("medium")))
    working_memory: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def new(
        cls,
        objective: str,
        user_id: str = "local",
        session_id: Optional[str] = None,
        permission_boundaries: Optional[dict[str, Any]] = None,
        budget_profile: str = "medium",
    ) -> TaskState:
        return cls(
            task_id=f"t_{uuid.uuid4().hex[:12]}",
            user_id=user_id,
            session_id=session_id or f"s_{uuid.uuid4().hex[:10]}",
            objective=objective,
            permission_boundaries=permission_boundaries or {},
            budget=asdict(resolve_budget(budget_profile)),
        )

    def transition(self, new_status: TaskStatus | str, reason: str = "", explanation: str = "") -> None:
        target = new_status.value if isinstance(new_status, TaskStatus) else str(new_status)
        allowed = VALID_TRANSITIONS.get(self.status, set())
        if target not in allowed:
            raise InvalidStateTransitionError(f"Invalid transition {self.status!r} -> {target!r}")
        self.status = target
        self.task_version += 1
        self.updated_at = time.time()
        if reason:
            self.termination_reason = reason
        if explanation:
            self.termination_explanation = explanation

    def to_json(self) -> str:
        return redact_secrets(json.dumps(asdict(self), ensure_ascii=False))

    @classmethod
    def from_json(cls, raw: str) -> TaskState:
        data = json.loads(raw)
        data["plan"] = [SubtaskRecord(**s) for s in data.get("plan", [])]
        data["errors"] = [ErrorRecord(**e) for e in data.get("errors", [])]
        data["verification_evidence"] = [VerificationEvidence(**v) for v in data.get("verification_evidence", [])]
        data["checkpoints"] = [CheckpointRecord(**c) for c in data.get("checkpoints", [])]
        if data.get("status") == "pending":
            data["status"] = TaskStatus.QUEUED.value
        return cls(**data)


_DB_INIT_LOCK = threading.Lock()


class TaskStateStore:
    """SQLite-backed durable state, worker leases, operation journal, and idempotency store."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or (Path.home() / ".freefall" / "engine_state.sqlite")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._task_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._init_db()

    def lock_for(self, task_id: str) -> threading.RLock:
        with self._locks_guard:
            lk = self._task_locks.get(task_id)
            if lk is None:
                lk = threading.RLock()
                self._task_locks[task_id] = lk
            return lk

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        try:
            conn.execute("PRAGMA busy_timeout=20000")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with _DB_INIT_LOCK:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS task_states (
                        task_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        state_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS idempotency_log (
                        task_id TEXT NOT NULL,
                        op_key TEXT NOT NULL,
                        result_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        PRIMARY KEY (task_id, op_key)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS operation_journal (
                        task_id TEXT NOT NULL,
                        op_key TEXT NOT NULL,
                        subtask_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        started_at REAL NOT NULL,
                        finished_at REAL,
                        result_json TEXT,
                        PRIMARY KEY (task_id, op_key)
                    )
                    """
                )
                conn.commit()

    def save_state(self, state: TaskState) -> None:
        with self.lock_for(state.task_id):
            state.updated_at = time.time()
            state.pending_subtasks = [s.id for s in state.plan if s.status != "done"]
            payload = state.to_json()
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO task_states (task_id, user_id, session_id, status, state_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        status = excluded.status,
                        state_json = excluded.state_json,
                        updated_at = excluded.updated_at
                    """,
                    (state.task_id, state.user_id, state.session_id, state.status, payload, state.updated_at),
                )
                conn.commit()

    def load_state(self, task_id: str, user_id: Optional[str] = None) -> Optional[TaskState]:
        with self._connect() as conn:
            if user_id is not None:
                row = conn.execute(
                    "SELECT state_json FROM task_states WHERE task_id = ? AND user_id = ?",
                    (task_id, user_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT state_json FROM task_states WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
        if not row:
            return None
        return TaskState.from_json(row[0])

    def list_resumable(self, user_id: str = "local") -> list[TaskState]:
        placeholders = ",".join("?" for _ in RESUMABLE_STATUSES)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT state_json FROM task_states
                WHERE user_id = ? AND status IN ({placeholders})
                ORDER BY updated_at DESC
                """,
                (user_id, *RESUMABLE_STATUSES),
            ).fetchall()
        return [TaskState.from_json(r[0]) for r in rows]

    def list_all(self, user_id: str = "local", limit: int = 50) -> list[TaskState]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT state_json FROM task_states WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [TaskState.from_json(r[0]) for r in rows]

    def acquire_lease(self, task_id: str, worker_id: str, ttl_s: float = 60.0) -> bool:
        with self.lock_for(task_id):
            state = self.load_state(task_id)
            if state is None:
                return False
            now = time.time()
            if state.worker_lease and state.worker_lease != worker_id and (now - state.heartbeat_at) < ttl_s:
                return False
            state.worker_lease = worker_id
            state.heartbeat_at = now
            self.save_state(state)
            return True

    def heartbeat(self, task_id: str, worker_id: str) -> None:
        with self.lock_for(task_id):
            state = self.load_state(task_id)
            if state is not None and state.worker_lease == worker_id:
                state.heartbeat_at = time.time()
                self.save_state(state)

    def release_lease(self, task_id: str, worker_id: str) -> None:
        with self.lock_for(task_id):
            state = self.load_state(task_id)
            if state is not None and state.worker_lease == worker_id:
                state.worker_lease = ""
                self.save_state(state)

    def get_idempotent_result(self, task_id: str, op_key: str) -> Optional[dict[str, Any]]:
        if not op_key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT result_json FROM idempotency_log WHERE task_id = ? AND op_key = ?",
                (task_id, op_key),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def record_idempotent_result(self, task_id: str, op_key: str, result: dict[str, Any]) -> None:
        if not op_key:
            return
        clean = redact_secrets(json.dumps(result, ensure_ascii=False))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO idempotency_log (task_id, op_key, result_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(task_id, op_key) DO UPDATE SET
                    result_json = excluded.result_json,
                    created_at = excluded.created_at
                """,
                (task_id, op_key, clean, time.time()),
            )
            conn.commit()

    def record_operation_started(self, task_id: str, op_key: str, subtask_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO operation_journal (task_id, op_key, subtask_id, status, started_at)
                VALUES (?, ?, ?, 'in_flight', ?)
                ON CONFLICT(task_id, op_key) DO UPDATE SET
                    status = 'in_flight',
                    started_at = excluded.started_at
                """,
                (task_id, op_key, subtask_id, time.time()),
            )
            conn.commit()

    def record_operation_finished(self, task_id: str, op_key: str, result: dict[str, Any]) -> None:
        clean = redact_secrets(json.dumps(result, ensure_ascii=False))
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE operation_journal
                SET status = 'committed', finished_at = ?, result_json = ?
                WHERE task_id = ? AND op_key = ?
                """,
                (time.time(), clean, task_id, op_key),
            )
            conn.commit()

    def get_in_flight_operation(self, task_id: str, op_key: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT subtask_id, status, started_at, result_json FROM operation_journal WHERE task_id = ? AND op_key = ?",
                (task_id, op_key),
            ).fetchone()
        if not row:
            return None
        return {
            "subtask_id": row[0],
            "status": row[1],
            "started_at": row[2],
            "result": json.loads(row[3]) if row[3] else None,
        }
