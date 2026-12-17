"""Central concurrent task manager, desktop control lease, and workspace locking."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .runner import DurableAgentRunner, ProgressCallback, RunOutcome
from .state import TaskState, TaskStateStore, TaskStatus


class DesktopControlLease:
    """Exclusive mutex lease for mouse, keyboard, and foreground-window control."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holder: str | None = None
        self._acquired_at: float = 0.0

    @contextmanager
    def acquire(self, task_id: str, timeout_s: float = 30.0) -> Iterator[bool]:
        ok = self._lock.acquire(timeout=timeout_s)
        if not ok:
            raise TimeoutError(f"Task {task_id} timed out waiting for exclusive desktop control lease")
        self._holder = task_id
        self._acquired_at = time.time()
        try:
            yield True
        finally:
            self._holder = None
            self._lock.release()

    @property
    def current_holder(self) -> str | None:
        return self._holder


_WORKSPACE_LOCKS: dict[str, threading.RLock] = {}
_WORKSPACE_LOCKS_GUARD = threading.Lock()


@contextmanager
def workspace_lock(workspace_root: Path) -> Iterator[None]:
    """Per-workspace lock preventing concurrent conflicting file mutations."""
    key = str(workspace_root.resolve()).lower()
    with _WORKSPACE_LOCKS_GUARD:
        lk = _WORKSPACE_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _WORKSPACE_LOCKS[key] = lk
    with lk:
        yield


@dataclass
class ManagedTask:
    task_id: str
    objective: str
    priority: int
    background: bool
    future: concurrent.futures.Future[RunOutcome]
    runner: DurableAgentRunner
    created_at: float = field(default_factory=time.time)


class TaskManager:
    """Concurrent foreground/background task scheduler with isolation and shared desktop lease."""

    def __init__(self, max_workers: int = 4) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="freefall-task")
        self.desktop_lease = DesktopControlLease()
        self._tasks: dict[str, ManagedTask] = {}
        self._lock = threading.Lock()

    def submit(
        self,
        runner: DurableAgentRunner,
        objective: str,
        *,
        context: dict[str, Any] | None = None,
        session_id: str | None = None,
        budget_profile: str | None = None,
        priority: int = 5,
        background: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> concurrent.futures.Future[RunOutcome]:
        runner.desktop_lease = self.desktop_lease
        fut = self._pool.submit(
            runner.run,
            objective,
            context=context,
            session_id=session_id,
            budget_profile=budget_profile,
            on_progress=on_progress,
        )
        return fut

    def run_concurrent(
        self,
        jobs: list[tuple[DurableAgentRunner, str, dict[str, Any] | None]],
    ) -> list[RunOutcome]:
        """Run multiple independent tasks concurrently and collect all verified outcomes."""
        futures = [
            self.submit(runner, obj, context=ctx, background=(i > 0))
            for i, (runner, obj, ctx) in enumerate(jobs)
        ]
        return [f.result() for f in futures]

    def shutdown(self, wait: bool = True) -> None:
        self._pool.shutdown(wait=wait)
