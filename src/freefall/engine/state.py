"""Persistent task state, checkpoints, and non-idempotent operation tracking."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from .security import redact_secrets


class TaskStatus(str, Enum):
    PENDING = "pending"
    PLANNING = "planning"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_INPUT = "waiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"


@dataclass
class SubtaskRecord:
    id: str
    title: str
    capability: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    expected_outcome: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    idempotent: bool = True
    idempotency_key: str = ""
    status: str = "pending"  # pending | running | done | failed | skipped
    attempts: int = 0
    result_summary: str = ""
    artifacts: list[str] = field(default_factory=list)


@dataclass
class ErrorRecord:
    timestamp: float
    subtask_id: str
    failure_class: str
    message: str
    recovered: bool = False


@dataclass
class VerificationEvidence:
    subtask_id: str
    verified: bool
    method: str
    details: str
    timestamp: float = field(default_factory=time.time)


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
    status: str = TaskStatus.PENDING.value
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
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @classmethod
    def new(
        cls,
        objective: str,
        user_id: str = "local",
        session_id: Optional[str] = None,
        permission_boundaries: Optional[dict[str, Any]] = None,
    ) -> TaskState:
        return cls(
            task_id=f"t_{uuid.uuid4().hex[:12]}",
            user_id=user_id,
            session_id=session_id or f"s_{uuid.uuid4().hex[:10]}",
            objective=objective,
            permission_boundaries=permission_boundaries or {},
        )

    def to_json(self) -> str:
        return redact_secrets(json.dumps(asdict(self), ensure_ascii=False))

    @classmethod
    def from_json(cls, raw: str) -> TaskState:
        d = json.loads(raw)
        d["plan"] = [SubtaskRecord(**s) for s in d.get("plan", [])]
        d["errors"] = [ErrorRecord(**e) for e in d.get("errors", [])]
        d["verification_evidence"] = [VerificationEvidence(**v) for v in d.get("verification_evidence", [])]
        d["checkpoints"] = [CheckpointRecord(**c) for c in d.get("checkpoints", [])]
        return cls(**d)


_DB_INIT_LOCK = threading.Lock()


class TaskStateStore:
    """SQLite-backed durable state and idempotency store (concurrent-safe)."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or (Path.home() / ".freefall" / "engine_state.sqlite")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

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
            conn.commit()

    def save_state(self, state: TaskState) -> None:
        state.updated_at = time.time()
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
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT state_json FROM task_states
                WHERE user_id = ? AND status IN ('pending', 'planning', 'running', 'paused')
                ORDER BY updated_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [TaskState.from_json(r[0]) for r in rows]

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
                INSERT OR REPLACE INTO idempotency_log (task_id, op_key, result_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (task_id, op_key, clean, time.time()),
            )
            conn.commit()
