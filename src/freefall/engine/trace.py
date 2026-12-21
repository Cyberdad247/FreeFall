"""Structured execution traces, latency measurements, and redacted diagnostics."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .security import redact_secrets


@dataclass
class ExecutionTracer:
    """Writes redacted structured JSONL execution traces for diagnosability."""

    task_id: str
    trace_dir: Optional[Path] = None
    events: list[dict[str, Any]] = field(default_factory=list)
    _start_t: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        if self.trace_dir is not None:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            self.trace_path: Optional[Path] = self.trace_dir / f"{self.task_id}.trace.jsonl"
        else:
            self.trace_path = None

    def record(self, event_type: str, **fields: Any) -> dict[str, Any]:
        clean_fields: dict[str, Any] = {}
        for k, v in fields.items():
            if isinstance(v, str):
                clean_fields[k] = redact_secrets(v)
            else:
                clean_fields[k] = v
        record = {
            "t_ms": round((time.monotonic() - self._start_t) * 1000.0, 2),
            "ts": time.time(),
            "task_id": self.task_id,
            "event": event_type,
            **clean_fields,
        }
        self.events.append(record)
        if self.trace_path is not None:
            with self.trace_path.open("a", encoding="utf-8") as fh:
                fh.write(redact_secrets(json.dumps(record, ensure_ascii=False)) + "\n")
        return record
    
    # Compatibility alias; records are local diagnostics, not wire events.
    emit = record
    
    def summary(self) -> dict[str, Any]:
        failures: dict[str, int] = {}
        for ev in self.events:
            if ev.get("event") == "error_classified":
                fc = str(ev.get("failure_class", "unknown"))
                failures[fc] = failures.get(fc, 0) + 1
        return {
            "task_id": self.task_id,
            "trace_path": str(self.trace_path) if self.trace_path else "",
            "event_count": len(self.events),
            "elapsed_ms": round((time.monotonic() - self._start_t) * 1000.0, 2),
            "failure_counts": failures,
        }
