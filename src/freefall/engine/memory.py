"""Task-scoped persistent working memory with structured compaction."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .security import redact_secrets


@dataclass
class WorkingMemory:
    """Structured task-scoped working memory that compacts cleanly without losing the objective."""

    task_id: str
    user_id: str
    objective: str
    observations: list[str] = field(default_factory=list)
    relevant_files: list[str] = field(default_factory=list)
    repair_attempts: list[dict[str, Any]] = field(default_factory=list)
    user_corrections: list[str] = field(default_factory=list)
    acceptance_criteria: dict[str, Any] = field(default_factory=dict)
    compacted_summary: str = ""
    resource_usage: dict[str, Any] = field(default_factory=lambda: {"tool_calls": 0, "model_calls": 0, "tokens_est": 0})
    max_observations: int = 40

    def add_observation(self, note: str) -> None:
        clean = redact_secrets(str(note).strip())
        if not clean:
            return
        self.observations.append(clean[:500])
        if len(self.observations) > self.max_observations:
            self.compact()

    def add_relevant_file(self, path: str) -> None:
        norm = str(path).replace("\\", "/")
        if norm and norm not in self.relevant_files:
            self.relevant_files.append(norm)
            if len(self.relevant_files) > 100:
                self.relevant_files = self.relevant_files[-100:]

    def record_repair_attempt(self, subtask_id: str, error: str, strategy: str, succeeded: bool) -> None:
        self.repair_attempts.append({
            "ts": round(time.time(), 3),
            "subtask_id": subtask_id,
            "error": redact_secrets(error)[:240],
            "strategy": strategy,
            "succeeded": succeeded,
        })
        if len(self.repair_attempts) > 50:
            self.repair_attempts = self.repair_attempts[-50:]

    def add_user_correction(self, correction: str) -> None:
        clean = redact_secrets(correction.strip())
        if clean:
            self.user_corrections.append(clean[:400])

    def compact(self) -> None:
        """Compact older observations into a structured summary while preserving objective and recent facts."""
        if len(self.observations) <= 12:
            return
        head = self.observations[:-10]
        tail = self.observations[-10:]
        bullets = "; ".join(h[:120] for h in head[-12:])
        prior = f"{self.compacted_summary} | " if self.compacted_summary else ""
        self.compacted_summary = (prior + bullets)[-2400:]
        self.observations = tail

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, task_id: str, user_id: str, objective: str) -> WorkingMemory:
        if not data:
            return cls(task_id=task_id, user_id=user_id, objective=objective)
        return cls(
            task_id=data.get("task_id", task_id),
            user_id=data.get("user_id", user_id),
            objective=data.get("objective", objective),
            observations=list(data.get("observations", [])),
            relevant_files=list(data.get("relevant_files", [])),
            repair_attempts=list(data.get("repair_attempts", [])),
            user_corrections=list(data.get("user_corrections", [])),
            acceptance_criteria=dict(data.get("acceptance_criteria", {})),
            compacted_summary=str(data.get("compacted_summary", "")),
            resource_usage=dict(data.get("resource_usage", {"tool_calls": 0, "model_calls": 0, "tokens_est": 0})),
        )
