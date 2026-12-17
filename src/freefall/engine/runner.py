"""Durable autonomous agent runner for Freefall."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from freefall.engine.coding import CodingEngine
from freefall.engine.planner import Capability, HierarchicalPlanner
from freefall.engine.recovery import FailureClass, RecoveryEngine
from freefall.engine.security import (
    AuthorizationError,
    AuthorizationGuard,
    PermissionPolicy,
    detect_prompt_injection,
    redact_secrets,
)
from freefall.engine.state import (
    CheckpointRecord,
    ErrorRecord,
    SubtaskRecord,
    TaskState,
    TaskStateStore,
    TaskStatus,
)
from freefall.engine.trace import ExecutionTracer
from freefall.engine.verifier import verify_subtask, verify_task_completion


@dataclass
class RunOutcome:
    task_id: str
    status: str
    verified: bool
    summary: str
    completed_subtasks: list[str] = field(default_factory=list)
    pending_subtasks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    unmet_criteria: list[str] = field(default_factory=list)
    trace_summary: dict[str, Any] = field(default_factory=dict)


ProgressCallback = Callable[[str, dict[str, Any]], None]
ToolHandler = Callable[[SubtaskRecord, TaskState], dict[str, Any]]


class DurableAgentRunner:
    """Executes tasks through Understand -> Plan -> Execute -> Observe -> Verify -> Recover -> Replan -> Continue."""

    def __init__(
        self,
        policy: PermissionPolicy,
        store: TaskStateStore | None = None,
        planner: HierarchicalPlanner | None = None,
        recovery: RecoveryEngine | None = None,
        custom_handlers: dict[str, ToolHandler] | None = None,
        max_wall_seconds: float = 300.0,
        max_total_steps: int = 100,
    ) -> None:
        self.policy = policy
        self.guard = AuthorizationGuard(policy)
        self.store = store or TaskStateStore()
        self.planner = planner or HierarchicalPlanner()
        self.recovery = recovery or RecoveryEngine(max_retries=3, base_backoff_s=0.05, max_backoff_s=0.5)
        self.coding = CodingEngine(self.guard)
        self.custom_handlers = dict(custom_handlers or {})
        self.max_wall_seconds = max_wall_seconds
        self.max_total_steps = max_total_steps
        self._cancel_flags: dict[str, threading.Event] = {}

    def cancel(self, task_id: str) -> None:
        ev = self._cancel_flags.setdefault(task_id, threading.Event())
        ev.set()
        state = self.store.load_state(task_id, user_id=self.policy.user_id)
        if state is not None and state.status not in (TaskStatus.COMPLETED.value, TaskStatus.FAILED.value):
            state.cancelled = True
            state.status = TaskStatus.CANCELLED.value
            state.termination_reason = "user_cancelled"
            self.store.save_state(state)

    def run(
        self,
        objective: str,
        context: dict[str, Any] | None = None,
        session_id: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        state = TaskState.new(
            objective=objective,
            user_id=self.policy.user_id,
            session_id=session_id,
            permission_boundaries={
                "workspace_root": str(self.policy.workspace_root),
                "allow_fs_read": self.policy.allow_fs_read,
                "allow_fs_write": self.policy.allow_fs_write,
                "allow_terminal": self.policy.allow_terminal,
                "allow_git": self.policy.allow_git,
                "allow_desktop": self.policy.allow_desktop,
                "allow_browser": self.policy.allow_browser,
            },
        )
        tracer = ExecutionTracer(state.task_id)
        tracer.emit("task_understand", objective=redact_secrets(objective))

        # Prompt-injection defense at ingress
        injections = detect_prompt_injection(objective)
        if injections and not (context or {}).get("allow_untrusted", False):
            state.status = TaskStatus.BLOCKED.value
            state.termination_reason = f"prompt_injection_blocked:{','.join(injections)}"
            state.errors.append(
                ErrorRecord(
                    timestamp=time.time(),
                    subtask_id="ingress",
                    failure_class=FailureClass.PERMISSION.value,
                    message=f"Blocked suspected prompt injection: {injections}",
                    recovered=False,
                )
            )
            self.store.save_state(state)
            tracer.emit("task_blocked", reason=state.termination_reason)
            return RunOutcome(
                task_id=state.task_id,
                status=state.status,
                verified=False,
                summary=f"Blocked by security policy: {state.termination_reason}",
                errors=[state.termination_reason],
                trace_summary=tracer.summary(),
            )

        state.plan = self.planner.build_plan(objective, context=context)
        state.status = TaskStatus.RUNNING.value
        self.store.save_state(state)
        tracer.emit("task_planned", subtask_count=len(state.plan))
        if on_progress:
            on_progress("planned", {"task_id": state.task_id, "subtasks": len(state.plan)})

        return self._execute_loop(state, tracer, on_progress=on_progress)

    def resume(
        self,
        task_id: str,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        state = self.store.load_state(task_id, user_id=self.policy.user_id)
        if state is None:
            raise AuthorizationError(f"Task {task_id} not found for user {self.policy.user_id}")
        tracer = ExecutionTracer(state.task_id)
        if state.cancelled or state.status == TaskStatus.CANCELLED.value:
            return self._build_outcome(state, False, ["task_cancelled"], tracer)
        if state.status == TaskStatus.COMPLETED.value:
            ok, unmet = verify_task_completion(state, self.coding)
            if ok:
                return self._build_outcome(state, True, [], tracer)
        # Reset any in-progress step from a crash back to pending
        for sub in state.plan:
            if sub.status == "running":
                sub.status = "pending"
        state.status = TaskStatus.RUNNING.value
        self.store.save_state(state)
        tracer.emit("task_resumed", completed=len(state.completed_subtasks))
        return self._execute_loop(state, tracer, on_progress=on_progress)

    def _execute_loop(
        self,
        state: TaskState,
        tracer: ExecutionTracer,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        cancel_ev = self._cancel_flags.setdefault(state.task_id, threading.Event())
        started = time.monotonic()
        total_iterations = 0

        while True:
            if cancel_ev.is_set() or state.cancelled:
                state.cancelled = True
                state.status = TaskStatus.CANCELLED.value
                state.termination_reason = "user_cancelled"
                self.store.save_state(state)
                tracer.emit("task_cancelled")
                return self._build_outcome(state, False, ["user_cancelled"], tracer)

            if time.monotonic() - started > self.max_wall_seconds:
                state.status = TaskStatus.FAILED.value
                state.termination_reason = "wall_timeout"
                self.store.save_state(state)
                tracer.emit("task_timeout", elapsed_s=round(time.monotonic() - started, 3))
                return self._build_outcome(state, False, ["wall_timeout"], tracer)

            if total_iterations >= self.max_total_steps:
                state.status = TaskStatus.FAILED.value
                state.termination_reason = "max_steps_reached"
                self.store.save_state(state)
                tracer.emit("task_max_steps", steps=total_iterations)
                return self._build_outcome(state, False, ["max_steps_reached"], tracer)

            next_sub = self._pick_next_subtask(state)
            if next_sub is None:
                # Check if all subtasks completed or if blocked on failed dependency
                incomplete = [s for s in state.plan if s.status != "done"]
                if not incomplete:
                    ok, unmet = verify_task_completion(state, self.coding)
                    if ok:
                        state.status = TaskStatus.COMPLETED.value
                        state.termination_reason = "verified_complete"
                        self.store.save_state(state)
                        tracer.emit("task_completed", verified=True)
                        return self._build_outcome(state, True, [], tracer)
                    state.status = TaskStatus.FAILED.value
                    state.termination_reason = "verification_failed"
                    self.store.save_state(state)
                    tracer.emit("task_verification_failed", unmet=unmet)
                    return self._build_outcome(state, False, unmet, tracer)

                state.status = TaskStatus.FAILED.value
                state.termination_reason = "blocked_dependencies"
                self.store.save_state(state)
                tracer.emit("task_blocked_dependencies", pending=[s.id for s in incomplete])
                return self._build_outcome(state, False, ["blocked_dependencies"], tracer)

            total_iterations += 1
            self._run_subtask(state, next_sub, tracer, on_progress=on_progress)

    def _pick_next_subtask(self, state: TaskState) -> SubtaskRecord | None:
        completed = set(state.completed_subtasks)
        for sub in state.plan:
            if sub.status == "pending" and all(dep in completed for dep in sub.depends_on):
                return sub
        return None

    def _run_subtask(
        self,
        state: TaskState,
        sub: SubtaskRecord,
        tracer: ExecutionTracer,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        # Idempotency check for non-idempotent ops
        op_key = sub.idempotency_key or f"{sub.id}:{sub.action}"
        if not sub.idempotent:
            prior = self.store.get_idempotent_result(state.task_id, op_key)
            if prior is not None:
                sub.status = "done"
                if sub.id not in state.completed_subtasks:
                    state.completed_subtasks.append(sub.id)
                state.tool_results[sub.id] = prior
                self.store.save_state(state)
                tracer.emit("subtask_idempotent_skip", subtask_id=sub.id)
                return

        sub.status = "running"
        sub.attempts += 1
        self.store.save_state(state)
        tracer.emit("subtask_start", subtask_id=sub.id, action=sub.action, attempt=sub.attempts)
        if on_progress:
            on_progress("subtask_start", {"subtask_id": sub.id, "title": sub.title, "attempt": sub.attempts})

        try:
            self.guard.check_capability(sub.capability)
            result = self._dispatch_action(sub, state)
            exit_code = result.get("exit_code")
            if result.get("ok") is False or (exit_code is not None and int(exit_code) != 0):
                err_msg = str(result.get("error") or result.get("stderr") or result.get("stdout") or "action failed")
                raise RuntimeError(err_msg)

            # Independent verification
            evidence = verify_subtask(sub, result, self.coding)
            state.verification_evidence.append(evidence)
            if not evidence.verified:
                raise RuntimeError(f"verification failed: {evidence.details}")

            sub.status = "done"
            sub.result_summary = redact_secrets(str(result.get("summary") or evidence.details))[:300]
            state.tool_results[sub.id] = result
            if sub.id not in state.completed_subtasks:
                state.completed_subtasks.append(sub.id)
            if not sub.idempotent:
                self.store.record_idempotent_result(state.task_id, op_key, result)

            state.checkpoints.append(
                CheckpointRecord(
                    seq=len(state.checkpoints) + 1,
                    timestamp=time.time(),
                    completed_ids=list(state.completed_subtasks),
                    pending_ids=[s.id for s in state.plan if s.status != "done"],
                    note=sub.result_summary,
                )
            )
            self.store.save_state(state)
            tracer.emit("subtask_verified", subtask_id=sub.id, summary=sub.result_summary)
            if on_progress:
                on_progress("subtask_done", {"subtask_id": sub.id, "title": sub.title})

        except AuthorizationError as exc:
            err_msg = redact_secrets(str(exc))
            sub.status = "failed"
            state.errors.append(
                ErrorRecord(
                    timestamp=time.time(),
                    subtask_id=sub.id,
                    failure_class=FailureClass.PERMISSION.value,
                    message=err_msg,
                    recovered=False,
                )
            )
            state.status = TaskStatus.BLOCKED.value
            state.termination_reason = f"permission_denied:{sub.id}"
            self.store.save_state(state)
            tracer.emit("subtask_permission_denied", subtask_id=sub.id, error=err_msg)

        except Exception as exc:
            err_msg = redact_secrets(str(exc))
            action_sig = f"{sub.action}:{sorted(sub.params.keys())}"
            decision = self.recovery.decide(err_msg, attempt=sub.attempts, action_sig=action_sig)
            state.retry_counts[sub.id] = sub.attempts
            state.errors.append(
                ErrorRecord(
                    timestamp=time.time(),
                    subtask_id=sub.id,
                    failure_class=decision.failure_class.value,
                    message=err_msg,
                    recovered=decision.should_retry or decision.should_replan,
                )
            )
            tracer.emit(
                "subtask_error",
                subtask_id=sub.id,
                failure_class=decision.failure_class.value,
                strategy=decision.strategy,
                error=err_msg[:240],
            )

            if decision.should_retry:
                if decision.backoff_s > 0:
                    time.sleep(decision.backoff_s)
                sub.status = "pending"
                self.store.save_state(state)
            elif decision.should_replan:
                new_plan = self.planner.replan_on_failure(state, sub, decision.failure_class, err_msg)
                if new_plan != state.plan:
                    state.plan = new_plan
                    state.status = TaskStatus.PLANNING.value
                    self.store.save_state(state)
                    tracer.emit("task_replanned", subtask_id=sub.id, new_len=len(new_plan))
                else:
                    sub.status = "failed"
                    self.store.save_state(state)
            else:
                sub.status = "failed"
                self.store.save_state(state)

    def _dispatch_action(self, sub: SubtaskRecord, state: TaskState) -> dict[str, Any]:
        if sub.action in self.custom_handlers:
            return self.custom_handlers[sub.action](sub, state)

        p = sub.params
        if sub.action == "index_codebase":
            idx = self.coding.index_codebase()
            return {
                "ok": True,
                "files": idx.files[:200],
                "symbols": idx.symbols,
                "summary": f"Indexed {len(idx.files)} files",
            }
        if sub.action == "search_code":
            matches = self.coding.search_code(str(p.get("pattern", "")))
            return {"ok": True, "matches": matches, "summary": f"Found {len(matches)} matches"}
        if sub.action == "read_file":
            content = self.coding.read_file(str(p["path"]))
            return {"ok": True, "content": content, "summary": f"Read {len(content)} chars"}
        if sub.action == "write_file":
            out_path = str(self.coding.write_file(str(p["path"]), str(p["content"])))
            return {"ok": True, "path": out_path, "artifacts": [out_path], "summary": f"Wrote {out_path}"}
        if sub.action == "edit_file":
            out_path = str(self.coding.edit_file(str(p["path"]), str(p["target"]), str(p["replacement"])))
            return {"ok": True, "path": out_path, "artifacts": [out_path], "summary": f"Edited {out_path}"}
        if sub.action == "validate_syntax":
            ok, msg = self.coding.validate_syntax(str(p["path"]))
            return {"ok": ok, "exit_code": 0 if ok else 1, "error": "" if ok else msg, "summary": msg}
        if sub.action == "run_terminal":
            res = self.coding.run_terminal(str(p["command"]), timeout_s=float(p.get("timeout_s", 60.0)))
            return {
                "ok": res.exit_code == 0,
                "exit_code": res.exit_code,
                "stdout": res.stdout,
                "stderr": res.stderr,
                "summary": res.stdout.splitlines()[-1] if res.stdout.strip() else f"exit={res.exit_code}",
            }
        if sub.action == "run_tests":
            res = self.coding.run_tests(test_cmd=p.get("test_cmd"))
            return {
                "ok": res.passed,
                "exit_code": res.exit_code,
                "summary": res.summary,
                "output": res.output,
            }
        if sub.action == "git_status":
            res = self.coding.git_status()
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout, "stderr": res.stderr, "summary": res.stdout or "clean"}
        if sub.action == "git_diff":
            res = self.coding.git_diff()
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout, "stderr": res.stderr, "summary": res.stdout or "no diff"}
        if sub.action == "diagnose_runtime_error":
            diag = self.coding.diagnose_runtime_error(str(p.get("output", "")))
            return {"ok": True, "diagnosis": diag, "summary": f"Diagnosed: {diag['kind']}"}
        if sub.action == "refresh_environment":
            return {"ok": True, "summary": f"Refreshed environment ({p.get('reason', 'recovery')})"}
        if sub.action == "process_data":
            if p.get("path"):
                content = self.coding.read_file(str(p["path"]))
                return {"ok": True, "summary": f"Processed {len(content)} bytes from {p['path']}"}
            return {"ok": True, "summary": f"Processed data task: {p.get('objective', '')[:120]}"}
        if sub.action == "noop":
            return {"ok": True, "summary": "noop ok"}

        raise ValueError(f"No handler registered for action '{sub.action}' (capability={sub.capability})")

    def _build_outcome(
        self,
        state: TaskState,
        verified: bool,
        unmet: list[str],
        tracer: ExecutionTracer,
    ) -> RunOutcome:
        pending = [s.id for s in state.plan if s.status != "done"]
        errs = [f"{e.subtask_id}:{e.failure_class}:{e.message}" for e in state.errors[-5:]]
        if verified:
            summary = f"Completed and verified {len(state.completed_subtasks)}/{len(state.plan)} subtasks."
        else:
            summary = (
                f"Stopped ({state.termination_reason or state.status}): "
                f"{len(state.completed_subtasks)}/{len(state.plan)} subtasks completed."
            )
        return RunOutcome(
            task_id=state.task_id,
            status=state.status,
            verified=verified,
            summary=summary,
            completed_subtasks=list(state.completed_subtasks),
            pending_subtasks=pending,
            errors=errs,
            unmet_criteria=list(unmet),
            trace_summary=tracer.summary(),
        )
