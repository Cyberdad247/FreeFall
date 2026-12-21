"""Durable autonomous agent runner with live AI tool-calling loop and DAG execution."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..providers.base import Message
from .coding import CodingEngine
from .computer_use import BrowserDiagnostics
from .memory import WorkingMemory
from .planner import Capability, HierarchicalPlanner, analyze_intent, classify_intent_with_router, extract_requirements
from .recovery import ActionLoopDetector, FailureClass, RecoveryEngine
from .router import ModelCandidate, ModelResponse, ModelRouter
from .security import (
    AuthorizationError,
    AuthorizationGuard,
    PermissionPolicy,
    detect_prompt_injection,
    redact_secrets,
    sanitize_untrusted_text,
)
from .state import (
    CheckpointRecord,
    ErrorRecord,
    SubtaskRecord,
    TaskState,
    TaskStateStore,
    TaskStatus,
)
from .tools import ToolRegistry, format_tools_for_prompt
from .trace import ExecutionTracer
from .verifier import verify_requirements, verify_subtask, verify_task_completion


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
    termination_reason: str = ""
    termination_explanation: str = ""
    answer: str = ""
    models_invoked: list[str] = field(default_factory=list)
    executed_tools: list[dict[str, Any]] = field(default_factory=list)


ProgressCallback = Callable[[str, dict[str, Any]], None]
ToolHandler = Callable[[SubtaskRecord, TaskState], dict[str, Any]]
CustomModelCaller = Callable[[ModelCandidate, list[Message], int], Any]

_AI_SYSTEM_PROMPT = """You are Freefall's autonomous software engineering and computer-use reasoning agent.
You must solve the user's request inside the authorized workspace using ONLY the provided tools.
Never fabricate outputs, test results, or file contents. Always inspect the workspace first, maintain an explicit step plan, write complete non-placeholder implementations (use append_file in chunks for very large files), validate syntax, run build/test suites AFTER your final code edit, diagnose any errors from stdout/stderr/exit codes, fix them, and ONLY call finish_task(summary=..., evidence=[...]) once every step is done and verified.

Respond ONLY with a single valid JSON object matching this schema:
{
  "thought": "concise technical reasoning",
  "plan_steps": [{"id": "s1", "title": "...", "status": "pending|in_progress|done|failed"}],
  "status": "continue" | "blocked",
  "tool_calls": [
    {"tool": "<tool_name>", "args": { ... }}
  ],
  "question": "only when status == blocked"
}
Rules:
- Put complete file contents in write_file args (or write_file + append_file chunks for very large files; no truncation, no TODO stubs).
- Track your step checklist via plan_steps or update_plan so every completed step is marked "done".
- ONLY finish_task(summary=..., evidence=[...]) can end the run; never stop with a plain text reply.
- Batch multiple related read_file or independent write_file/run_tests calls together in tool_calls in one turn whenever safe to minimize round-trips.
- On Windows, prefer run_tests (with no args) or pytest rather than assuming unix tools.
- After any failure, inspect the failed command, exit_code, stdout/stderr, traceback, and relevant file, then make a concrete fix instead of repeating the same failing call.
- Never call request_clarification just because a build/test error occurred; diagnose and fix technical errors yourself.
- When creating tests, write thorough automated pytest/unit tests that actually verify the requested features.
- When the user forbids editing files or running commands (or asks an explanation/coding question only), DO NOT call write_file, append_file, apply_patch, create_directory, run_terminal, run_tests, or run_build; provide the COMPLETE answer directly in finish_task args.summary with evidence.
- Never use generic summaries like "Done" or "Completed"; `finish_task.summary` is displayed directly to the user as the final answer.
"""


class DurableAgentRunner:
    """Executes tasks through Understand -> Inspect -> Plan -> Execute -> Observe -> Diagnose -> Repair -> Test -> Verify."""

    def __init__(
        self,
        policy: PermissionPolicy,
        store: TaskStateStore | None = None,
        planner: HierarchicalPlanner | None = None,
        recovery: RecoveryEngine | None = None,
        router: ModelRouter | None = None,
        custom_handlers: dict[str, ToolHandler] | None = None,
        model_caller: CustomModelCaller | None = None,
        preferred_model: str | None = None,
        max_wall_seconds: float | None = None,
        max_total_steps: int | None = None,
        budget_profile: str = "medium",
        desktop_lease: Any | None = None,
    ) -> None:
        self.policy = policy
        self.guard = AuthorizationGuard(policy)
        self.store = store or TaskStateStore()
        self.planner = planner or HierarchicalPlanner()
        self.recovery = recovery or RecoveryEngine(max_retries=3, base_backoff_s=0.05, max_backoff_s=0.5)
        self.router = router or ModelRouter()
        self.coding = CodingEngine(self.guard)
        self.tools = ToolRegistry(self.guard, self.coding)
        self.custom_handlers = dict(custom_handlers or {})
        self.model_caller = model_caller
        self.preferred_model = preferred_model
        self.budget_profile = budget_profile
        self._override_wall_s = max_wall_seconds
        self._override_steps = max_total_steps
        self.desktop_lease = desktop_lease
        self._cancel_flags: dict[str, threading.Event] = {}
        self._pause_flags: dict[str, threading.Event] = {}

    def cancel(self, task_id: str) -> None:
        ev = self._cancel_flags.setdefault(task_id, threading.Event())
        ev.set()
        state = self.store.load_state(task_id, user_id=self.policy.user_id)
        if state is not None and state.status not in (TaskStatus.COMPLETED.value, TaskStatus.FAILED.value):
            state.cancelled = True
            state.generation_id += 1
            state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled by user request.")
            self.store.save_state(state)

    def pause(self, task_id: str) -> None:
        ev = self._pause_flags.setdefault(task_id, threading.Event())
        ev.set()
        state = self.store.load_state(task_id, user_id=self.policy.user_id)
        if state is not None and state.status not in (TaskStatus.COMPLETED.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value):
            state.transition(TaskStatus.PAUSED, "user_paused", "Task paused at safe checkpoint.")
            self.store.save_state(state)

    def redirect(self, task_id: str, correction: str) -> None:
        state = self.store.load_state(task_id, user_id=self.policy.user_id)
        if state is not None:
            state.generation_id += 1
            mem = WorkingMemory.from_dict(state.working_memory, task_id=state.task_id, user_id=state.user_id, objective=state.objective)
            mem.add_user_correction(correction)
            state.working_memory = mem.to_dict()
            self.store.save_state(state)

    def _should_use_ai_loop(self, objective: str, context: dict[str, Any] | None) -> bool:
        ctx = context or {}
        if ctx.get("explicit_subtasks"):
            return False
        if ctx.get("target_file") and (ctx.get("content") is not None or (ctx.get("target") is not None and ctx.get("replacement") is not None)):
            return False
        if ctx.get("force_ai_loop"):
            return True
        if self.custom_handlers:
            return False
        domain = analyze_intent(objective).primary_domain
        return domain in {"coding", "fullstack", "website", "data", "hybrid_parallel"}

    def _is_cancelled(self, state: TaskState, cancel_ev: threading.Event) -> bool:
        if cancel_ev.is_set() or state.cancelled:
            return True
        persisted = self.store.load_state(state.task_id, user_id=self.policy.user_id)
        if persisted is not None and (persisted.cancelled or persisted.status == TaskStatus.CANCELLED.value):
            state.cancelled = True
            return True
        return False

    def _build_context_messages(
        self,
        conv_messages: list[Message],
        state: TaskState,
        executed_tools: list[dict[str, Any]],
        mem: WorkingMemory,
        file_list: str,
        max_chars: int = 24_000,
    ) -> list[Message]:
        """Token-aware context window builder preserving objective, plan, repo files, errors, and recent turns."""
        if len(conv_messages) <= 10 and sum(len(m.content) for m in conv_messages) <= max_chars:
            return list(conv_messages)

        cur_step = next(
            (s for s in state.plan if s.status == "in_progress"),
            next((s for s in state.plan if s.status == "pending"), None),
        )
        modified_files = list(dict.fromkeys(state.environment_state.get("modified_files") or mem.relevant_files))
        last_err = next(
            (r.get("error") or r.get("output") for r in reversed(executed_tools) if not r.get("ok") and (r.get("error") or r.get("output"))),
            state.errors[-1].message if state.errors else "",
        )
        compacted = Message(
            "user",
            f"[WORKING STATE SUMMARY]\n"
            f"OBJECTIVE: {sanitize_untrusted_text(state.objective)}\n"
            f"REPO FILES: {file_list}\n"
            f"MODIFIED FILES: {', '.join(modified_files) or '(none)'}\n"
            f"LAST ERROR: {str(last_err)[:1500] or '(none)'}\n"
            f"REPAIR ATTEMPTS: {len(mem.repair_attempts)}\n"
            f"PLAN CHECKLIST:\n{self._format_plan_checklist(state)}\n"
            f"CURRENT STEP: {cur_step.id + ': ' + cur_step.title if cur_step else 'final verification'}\n"
            f"RECENT TOOL RESULTS:\n{json.dumps(executed_tools[-6:], ensure_ascii=False, default=str)[:8000]}",
        )
        fixed = [conv_messages[0], conv_messages[1], compacted]
        budget = max(4000, max_chars - sum(len(m.content) for m in fixed))
        tail: list[Message] = []
        for msg in reversed(conv_messages[2:]):
            if budget - len(msg.content) < 0 and tail:
                break
            tail.append(msg)
            budget -= len(msg.content)
        tail.reverse()
        return fixed + tail

    def run(
        self,
        objective: str,
        context: dict[str, Any] | None = None,
        session_id: str | None = None,
        budget_profile: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        intent = classify_intent_with_router(objective, router=self.router if self.model_caller is None else None)
        chosen_profile = budget_profile or (intent.suggested_budget_profile if self.budget_profile == "medium" else self.budget_profile)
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
            budget_profile=chosen_profile,
        )
        if self._override_wall_s is not None:
            state.budget["max_wall_seconds"] = float(self._override_wall_s)
        if self._override_steps is not None:
            state.budget["max_iterations"] = int(self._override_steps)

        mem = WorkingMemory(task_id=state.task_id, user_id=state.user_id, objective=objective)
        state.working_memory = mem.to_dict()
        state.transition(TaskStatus.UNDERSTANDING)
        tracer = ExecutionTracer(state.task_id, trace_dir=self.store.db_path.parent / "traces")
        tracer.record("task_understand", objective=redact_secrets(objective), budget_profile=chosen_profile)

        injections = detect_prompt_injection(objective)
        if injections and not (context or {}).get("allow_untrusted", False):
            reason = f"prompt_injection_blocked:{','.join(injections)}"
            state.transition(TaskStatus.BLOCKED, reason, f"Blocked suspected prompt injection: {injections}")
            state.errors.append(
                ErrorRecord(timestamp=time.time(), subtask_id="ingress", failure_class=FailureClass.PERMISSION.value, message=f"Blocked suspected prompt injection: {injections}", recovered=False)
            )
            self.store.save_state(state)
            tracer.record("task_blocked", reason=reason)
            return self._build_outcome(state, False, [reason], tracer)

        if self._should_use_ai_loop(objective, context):
            state.environment_state["mode"] = "ai_loop"
            state.environment_state["requirements"] = extract_requirements(objective)
            state.environment_state["executed_tools"] = []
            state.environment_state["dirty_since_test"] = False
            state.environment_state["models_invoked"] = []
            state.transition(TaskStatus.PLANNING)
            state.plan = [SubtaskRecord("ai_goal", objective[:120], Capability.CODING.value, "ai_loop", {}, [], "Verified autonomous completion")]
            state.transition(TaskStatus.RUNNING)
            self.store.save_state(state)
            if on_progress:
                on_progress("planned", {"task_id": state.task_id, "subtasks": 1})
            try:
                return self._run_ai_coding_loop(state, tracer, on_progress=on_progress)
            finally:
                self.coding.cleanup_processes()
                self.tools.close()

        state.transition(TaskStatus.PLANNING)
        state.plan = self.planner.build_plan(objective, context=context, coding=self.coding)
        state.transition(TaskStatus.RUNNING)
        self.store.save_state(state)
        tracer.record("task_planned", subtask_count=len(state.plan))
        if on_progress:
            on_progress("planned", {"task_id": state.task_id, "subtasks": len(state.plan)})

        try:
            return self._execute_loop(state, tracer, on_progress=on_progress)
        finally:
            self.coding.cleanup_processes()
            self.tools.close()

    def resume(
        self,
        task_id: str,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        state = self.store.load_state(task_id, user_id=self.policy.user_id)
        if state is None:
            raise AuthorizationError(f"Task {task_id} not found for user {self.policy.user_id}")
        tracer = ExecutionTracer(state.task_id, trace_dir=self.store.db_path.parent / "traces")
        if state.cancelled or state.status == TaskStatus.CANCELLED.value:
            return self._build_outcome(state, False, ["task_cancelled"], tracer)
        if state.status == TaskStatus.COMPLETED.value:
            return self._build_outcome(state, True, [], tracer)

        self._pause_flags.pop(task_id, None)
        if self._override_wall_s is not None:
            state.budget["max_wall_seconds"] = float(self._override_wall_s)
        if self._override_steps is not None:
            state.budget["max_iterations"] = int(self._override_steps)

        if state.environment_state.get("mode") == "ai_loop":
            state.transition(TaskStatus.RUNNING, "", "")
            self.store.save_state(state)
            tracer.record("task_resumed", mode="ai_loop")
            try:
                return self._run_ai_coding_loop(state, tracer, on_progress=on_progress)
            finally:
                self.coding.cleanup_processes()
                self.tools.close()

        for sub in state.plan:
            if sub.status == "running":
                op_key = sub.idempotency_key or f"{sub.id}:{sub.action}"
                inflight = self.store.get_in_flight_operation(state.task_id, op_key)
                if not sub.idempotent and inflight and inflight.get("status") == "in_flight":
                    state.transition(
                        TaskStatus.WAITING_FOR_USER,
                        "reconcile_non_idempotent",
                        f"Crash occurred mid-flight on non-idempotent action '{sub.action}'. Confirm external state before retrying.",
                    )
                    self.store.save_state(state)
                    return self._build_outcome(state, False, ["reconcile_non_idempotent"], tracer)
                sub.status = "pending"

        state.transition(TaskStatus.RUNNING, "", "")
        self.store.save_state(state)
        tracer.record("task_resumed", completed=len(state.completed_subtasks))
        try:
            return self._execute_loop(state, tracer, on_progress=on_progress)
        finally:
            self.coding.cleanup_processes()
            self.tools.close()

    # ------------------------------------------------------------------
    # REAL ITERATIVE AI TOOL-CALLING CODING LOOP
    # ------------------------------------------------------------------
    def _apply_plan_updates(self, state: TaskState, parsed: dict[str, Any], tool_calls: list[dict[str, Any]]) -> bool:
        """Apply explicit plan checklist updates from model output or update_plan tool calls."""
        changed = False
        raw_steps = parsed.get("plan_steps")
        for tc in tool_calls:
            if tc.get("tool") == "update_plan":
                args = tc.get("args") or {}
                if args.get("steps"):
                    raw_steps = args["steps"]
                elif args.get("step_id") and args.get("status"):
                    for s in state.plan:
                        if s.id == str(args["step_id"]):
                            s.status = str(args["status"])
                            changed = True
        if isinstance(raw_steps, list) and raw_steps:
            existing_map = {s.id: s for s in state.plan}
            new_plan: list[SubtaskRecord] = []
            for idx, item in enumerate(raw_steps, start=1):
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or f"s{idx}")
                title = str(item.get("title") or sid)
                st_val = str(item.get("status") or (existing_map[sid].status if sid in existing_map else "pending"))
                if st_val not in ("pending", "in_progress", "done", "failed"):
                    st_val = "pending"
                rec = existing_map.get(sid) or SubtaskRecord(sid, title, Capability.CODING.value, "plan_step")
                rec.title = title
                rec.status = st_val
                new_plan.append(rec)
            if new_plan:
                state.plan = new_plan
                changed = True
        return changed

    @staticmethod
    def _format_plan_checklist(state: TaskState) -> str:
        return "\n".join(f"- [{s.status}] {s.id}: {s.title}" for s in state.plan) or "(no plan steps yet)"

    def _run_ai_coding_loop(
        self,
        state: TaskState,
        tracer: ExecutionTracer,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        cancel_ev = self._cancel_flags.setdefault(state.task_id, threading.Event())
        pause_ev = self._pause_flags.setdefault(state.task_id, threading.Event())
        started = time.monotonic()
        max_wall_s = float(state.budget.get("max_wall_seconds", 1800.0))
        if self._override_steps is not None:
            max_turns = int(self._override_steps)
        else:
            max_turns = max(40, int(state.budget.get("max_model_turns", 60)))

        mem = WorkingMemory.from_dict(state.working_memory, task_id=state.task_id, user_id=state.user_id, objective=state.objective)
        executed_tools: list[dict[str, Any]] = list(state.environment_state.get("executed_tools") or [])
        models_invoked: list[str] = list(state.environment_state.get("models_invoked") or [])
        dirty = bool(state.environment_state.get("dirty_since_test", False))
        reqs = list(state.environment_state.get("requirements") or extract_requirements(state.objective))
        loop_det = ActionLoopDetector(max_repeats=2)
        turns_used = 0
        stall_turns = 0
        step_repairs: dict[str, int] = dict(state.retry_counts or {})
        max_repair_attempts = 5

        repo_idx = self.coding.index_codebase()
        file_list = ", ".join(repo_idx.files[:60]) or "(empty workspace)"
        initial_prompt = (
            f"OBJECTIVE: {sanitize_untrusted_text(state.objective)}\n"
            f"REQUIREMENTS:\n- " + "\n- ".join(reqs) + "\n"
            f"WORKSPACE: {self.policy.workspace_root}\n"
            f"INITIAL FILES: {file_list}\n"
            f"USER CORRECTIONS: {mem.user_corrections}\n\n"
            f"AVAILABLE TOOLS:\n{format_tools_for_prompt()}\n\n"
            "First create your explicit step checklist in plan_steps, inspect files if needed, implement cleanly, run tests/build after your final edit, mark steps done, and end ONLY by calling finish_task(summary=..., evidence=[...])."
        )
        saved_msgs = state.environment_state.get("conv_messages")
        if isinstance(saved_msgs, list) and len(saved_msgs) >= 2:
            conv_messages = [Message(str(m.get("role", "user")), str(m.get("content", ""))) for m in saved_msgs]
            conv_messages.append(
                Message(
                    "user",
                    f"SESSION RESUMED. Current workspace files: {file_list}\n"
                    f"PLAN CHECKLIST:\n{self._format_plan_checklist(state)}\n"
                    "Continue from the current state without repeating completed work.",
                )
            )
        else:
            conv_messages = [Message("system", _AI_SYSTEM_PROMPT), Message("user", initial_prompt)]

        if on_progress:
            on_progress("status", {"phase": "planning", "task_id": state.task_id})

        while turns_used < max_turns:
            if self._is_cancelled(state, cancel_ev):
                state.cancelled = True
                if state.status != TaskStatus.CANCELLED.value:
                    state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled by user.")
                self.store.save_state(state)
                tracer.record("task_exit", outcome="cancelled", reason="user_cancelled")
                return self._build_outcome(state, False, ["user_cancelled"], tracer, models_invoked, executed_tools)

            if pause_ev.is_set() or state.status == TaskStatus.PAUSED.value:
                if state.status != TaskStatus.PAUSED.value:
                    state.transition(TaskStatus.PAUSED, "user_paused", "Paused at safe checkpoint.")
                self.store.save_state(state)
                tracer.record("task_exit", outcome="paused", reason="user_paused")
                return self._build_outcome(state, False, ["user_paused"], tracer, models_invoked, executed_tools)

            if time.monotonic() - started > max_wall_s:
                remaining = [f"{s.id}: {s.title} ({s.status})" for s in state.plan if s.status != "done"]
                state.transition(
                    TaskStatus.INCOMPLETE,
                    "budget_wall_incomplete",
                    f"Incomplete after {max_wall_s:.0f}s budget; remaining steps: {', '.join(remaining) or 'unverified'}",
                )
                self.store.save_state(state)
                tracer.record("task_exit", outcome="incomplete", reason="budget_wall_incomplete", remaining=remaining)
                return self._build_outcome(state, False, remaining or [state.termination_reason], tracer, models_invoked, executed_tools)

            turns_used += 1
            send_msgs = self._build_context_messages(conv_messages, state, executed_tools, mem, file_list)

            workload = "diagnosis" if (state.errors and turns_used > 1) else "coding"
            if on_progress:
                on_progress("status", {"phase": "repairing" if (state.errors and turns_used > 1) else "running", "turn": turns_used})
                on_progress("model_call", {"turn": turns_used, "workload": workload})

            ok, parsed, mresp = self.router.call_json(
                workload,
                send_msgs,
                max_tokens=4096,
                preferred_spec=self.preferred_model,
                custom_caller=self.model_caller,
            )
            if self._is_cancelled(state, cancel_ev):
                state.cancelled = True
                if state.status != TaskStatus.CANCELLED.value:
                    state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled by user during model call.")
                self.store.save_state(state)
                tracer.record("task_exit", outcome="cancelled", reason="user_cancelled")
                return self._build_outcome(state, False, ["user_cancelled"], tracer, models_invoked, executed_tools)
            if not ok:
                tracer.record("model_unavailable", turn=turns_used, error=mresp.error, finish_reason=mresp.finish_reason)
                state.errors.append(
                    ErrorRecord(timestamp=time.time(), subtask_id="ai_loop", failure_class=FailureClass.MODEL.value, message=mresp.error, recovered=False, strategy="provider_unavailable")
                )
                state.transition(TaskStatus.FAILED, "model_unavailable", mresp.error)
                self.store.save_state(state)
                tracer.record("task_exit", outcome="failed", reason="model_unavailable")
                return self._build_outcome(state, False, [mresp.error], tracer, models_invoked, executed_tools)

            if mresp.spec and mresp.spec not in models_invoked:
                models_invoked.append(mresp.spec)
            mem.resource_usage["model_calls"] = int(mem.resource_usage.get("model_calls", 0)) + 1
            tracer.record(
                "model_response",
                turn=turns_used,
                model=mresp.spec,
                latency_ms=mresp.latency_ms,
                finish_reason=mresp.finish_reason,
                continuations=mresp.continuations,
                input_tokens=mresp.input_tokens,
                output_tokens=mresp.output_tokens,
                status=parsed.get("status"),
            )

            tool_calls = list(parsed.get("tool_calls") or [])
            plan_changed = self._apply_plan_updates(state, parsed, tool_calls)
            clarification_q = ""

            if parsed.get("status") == "blocked":
                q = str(parsed.get("question") or "Clarification required to continue.")
                state.transition(TaskStatus.WAITING_FOR_USER, "user_input_required", q)
                self.store.save_state(state)
                tracer.record("task_exit", outcome="blocked", reason="user_input_required")
                return self._build_outcome(state, False, [q], tracer, models_invoked, executed_tools)

            conv_messages.append(Message("assistant", mresp.text[:3500]))

            if parsed.get("_plain_text_reply") or not tool_calls:
                stall_turns += 1
                msg = (
                    "You replied without calling any tool or finish_task. A plain text reply cannot end the task. "
                    "Continue executing your remaining plan steps with tools, or call finish_task(summary=..., evidence=[...]) once all steps are done and verified."
                )
                if stall_turns >= 4:
                    state.transition(TaskStatus.REPLANNING)
                    state.transition(TaskStatus.RUNNING)
                    msg = f"STALL DETECTED ({stall_turns} turns without tool progress). Re-plan remaining steps cleanly and invoke the next tool or finish_task now."
                    stall_turns = 0
                    tracer.record("stall_detected", turn=turns_used, strategy="replan")
                conv_messages.append(Message("user", msg))
                continue

            finish_tool_called = False
            candidate_answer = str(parsed.get("summary") or "").strip()
            finish_evidence: list[str] = []
            made_progress = plan_changed
            had_error = False

            turn_results_payload: list[dict[str, Any]] = []
            active_step = next((s for s in state.plan if s.status == "in_progress"), next((s for s in state.plan if s.status == "pending"), state.plan[0]))
            active_step_id = active_step.id

            for tc in tool_calls:
                if self._is_cancelled(state, cancel_ev):
                    break
                tname = str(tc.get("tool") or "")
                targs = dict(tc.get("args") or {})
                if tname == "update_plan":
                    turn_results_payload.append({"tool": "update_plan", "ok": True, "summary": "Plan checklist updated"})
                    made_progress = True
                    continue
                if tname == "finish_task":
                    finish_tool_called = True
                    if str(targs.get("summary") or "").strip():
                        candidate_answer = str(targs.get("summary")).strip()
                    ev_val = targs.get("evidence") or targs.get("acceptance_checks") or []
                    finish_evidence = [str(x) for x in ev_val] if isinstance(ev_val, list) else [str(ev_val)]
                    continue
                if tname == "request_clarification":
                    clarification_q = str(targs.get("question") or "Additional input required.")
                    break

                if on_progress:
                    on_progress("subtask_start", {"subtask_id": f"t{turns_used}", "title": f"{tname}({targs.get('path') or targs.get('command') or ''})"})

                sig = ActionLoopDetector.build_signature(state.task_id, tname, targs)
                try:
                    t_res = self.tools.execute(tname, targs)
                except AuthorizationError as aexc:
                    t_res = {"ok": False, "error": f"AuthorizationError: {aexc}", "exit_code": 1}
                except Exception as exc:
                    t_res = {"ok": False, "error": redact_secrets(str(exc)), "exit_code": 1}

                if tname in ("write_file", "append_file", "apply_patch", "install_dependencies") and t_res.get("ok"):
                    dirty = True
                    made_progress = True
                    if t_res.get("path"):
                        mods = list(state.environment_state.get("modified_files") or [])
                        p_str = str(t_res["path"])
                        if p_str not in mods:
                            mods.append(p_str)
                        state.environment_state["modified_files"] = mods
                if tname in ("run_tests", "run_build") and t_res.get("ok") and t_res.get("exit_code") == 0:
                    dirty = False
                    made_progress = True

                payload_snip = (
                    t_res.get("content")
                    or t_res.get("output")
                    or t_res.get("stdout")
                    or (json.dumps(t_res.get("entries"), ensure_ascii=False) if t_res.get("entries") is not None else "")
                    or (json.dumps(t_res.get("files"), ensure_ascii=False) if t_res.get("files") is not None else "")
                    or (json.dumps(t_res.get("matches"), ensure_ascii=False) if t_res.get("matches") is not None else "")
                    or ""
                )
                rec = {
                    "turn": turns_used,
                    "tool": tname,
                    "args_summary": {k: (f"<{len(str(v))} chars>" if k == "content" else str(v)[:160]) for k, v in targs.items()},
                    "ok": bool(t_res.get("ok")),
                    "exit_code": t_res.get("exit_code"),
                    "summary": redact_secrets(str(t_res.get("summary") or ""))[:400],
                    "error": redact_secrets(str(t_res.get("error") or t_res.get("stderr") or ""))[:4000],
                    "output": redact_secrets(str(payload_snip))[:8000],
                }
                executed_tools.append(rec)
                turn_results_payload.append({"tool": tname, "ok": rec["ok"], "exit_code": rec["exit_code"], "summary": rec["summary"], "error": rec["error"], "output": rec["output"]})
                mem.add_observation(f"T{turns_used} {tname}: ok={rec['ok']} {rec['summary']}")
                mem.resource_usage["tool_calls"] = int(mem.resource_usage.get("tool_calls", 0)) + 1
                if t_res.get("path"):
                    mem.add_relevant_file(str(t_res["path"]))

                if not rec["ok"]:
                    had_error = True
                    err_sig = rec["error"] or rec["output"] or "failed"
                    step_repairs[active_step_id] = step_repairs.get(active_step_id, 0) + 1
                    rep_cnt = step_repairs[active_step_id]
                    state.retry_counts[active_step_id] = rep_cnt
                    state.errors.append(ErrorRecord(timestamp=time.time(), subtask_id=active_step_id, failure_class="tool", message=err_sig[:240], recovered=(rep_cnt < max_repair_attempts)))
                    mem.record_repair_attempt(active_step_id, err_sig, f"repair_attempt_{rep_cnt}", rep_cnt < max_repair_attempts)
                    if on_progress:
                        on_progress("status", {"phase": "repairing", "attempt": rep_cnt, "max_attempts": max_repair_attempts})

                    if rep_cnt >= max_repair_attempts:
                        active_step.status = "failed"
                        active_step.result_summary = f"Failed after {rep_cnt} repair attempts: {err_sig[:200]}"
                        state.transition(TaskStatus.FAILED, "max_repairs_exceeded", active_step.result_summary)
                        self.store.save_state(state)
                        tracer.record("task_exit", outcome="failed", reason="max_repairs_exceeded", step_id=active_step_id, attempts=rep_cnt)
                        return self._build_outcome(state, False, [active_step.result_summary], tracer, models_invoked, executed_tools)

                    if loop_det.record(sig, err_sig[:120]):
                        turn_results_payload.append({"loop_warning": f"Repeated identical failing call {tname}. Inspect files and change strategy immediately."})
                        tracer.record("loop_detected", turn=turns_used, tool=tname)

                tracer.record("tool_executed", turn=turns_used, tool=tname, ok=rec["ok"], exit_code=rec["exit_code"])

            if had_error or not made_progress:
                if not finish_tool_called:
                    stall_turns += 1
            else:
                stall_turns = 0

            state.environment_state["executed_tools"] = executed_tools
            state.environment_state["dirty_since_test"] = dirty
            state.environment_state["models_invoked"] = models_invoked
            state.environment_state["conv_messages"] = [
                {"role": m.role, "content": m.content[:6000]} for m in conv_messages[-16:]
            ]
            state.working_memory = mem.to_dict()
            state.checkpoints.append(
                CheckpointRecord(
                    seq=len(state.checkpoints) + 1,
                    timestamp=time.time(),
                    completed_ids=[s.id for s in state.plan if s.status == "done"],
                    pending_ids=[s.id for s in state.plan if s.status != "done"],
                    note=f"Turn {turns_used} via {mresp.spec} (fr={mresp.finish_reason})",
                )
            )
            self.store.save_state(state)

            if clarification_q:
                state.transition(TaskStatus.WAITING_FOR_USER, "user_input_required", clarification_q)
                self.store.save_state(state)
                tracer.record("task_exit", outcome="blocked", reason="user_input_required")
                return self._build_outcome(state, False, [clarification_q], tracer, models_invoked, executed_tools)

            if finish_tool_called:
                if on_progress:
                    on_progress("status", {"phase": "verifying"})
                unfinished_steps = [f"{s.id}: {s.title} ({s.status})" for s in state.plan if s.id != "ai_goal" and s.status != "done"]
                v_ok, unmet, ev_list = verify_requirements(
                    state.objective,
                    self.coding,
                    executed_tools,
                    dirty_since_last_verification=dirty,
                    answer=candidate_answer,
                )
                if unfinished_steps:
                    v_ok = False
                    unmet = [f"Unfinished plan steps remain: {'; '.join(unfinished_steps)}"] + unmet

                if v_ok:
                    if self._is_cancelled(state, cancel_ev):
                        state.cancelled = True
                        if state.status != TaskStatus.CANCELLED.value:
                            state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled before completion.")
                        self.store.save_state(state)
                        tracer.record("task_exit", outcome="cancelled", reason="user_cancelled")
                        return self._build_outcome(state, False, ["user_cancelled"], tracer, models_invoked, executed_tools)
                    if len(state.plan) == 1 and state.plan[0].id == "ai_goal":
                        state.plan[0].status = "done"
                    state.completed_subtasks = [s.id for s in state.plan if s.status == "done"]
                    state.environment_state["final_answer"] = candidate_answer
                    state.environment_state["finish_evidence"] = finish_evidence
                    state.transition(TaskStatus.VERIFYING)
                    state.transition(TaskStatus.COMPLETED, "verified_complete", f"Verified: {'; '.join(ev_list)}")
                    self.store.save_state(state)
                    tracer.record("task_exit", outcome="completed", verified=True, evidence=ev_list, models=models_invoked)
                    return self._build_outcome(state, True, [], tracer, models_invoked, executed_tools, answer=candidate_answer)

                conv_messages.append(
                    Message(
                        "user",
                        f"TOOL RESULTS:\n{json.dumps(turn_results_payload, ensure_ascii=False)}\n\n"
                        f"finish_task REJECTED by independent verifier. Unmet items: {'; '.join(unmet)}. Fix these, update plan_steps status to done, and re-verify before calling finish_task.",
                    )
                )
                tracer.record("verification_rejected", turn=turns_used, unmet=unmet)
            else:
                stall_note = ""
                if stall_turns >= 4:
                    state.transition(TaskStatus.REPLANNING)
                    state.transition(TaskStatus.RUNNING)
                    stall_note = f"\nSTALL DETECTED ({stall_turns} turns without verified progress): change strategy and revise your plan steps!"
                    stall_turns = 0
                    tracer.record("stall_detected", turn=turns_used, strategy="replan")
                conv_messages.append(
                    Message(
                        "user",
                        f"TOOL RESULTS (turn {turns_used}):\n{json.dumps(turn_results_payload, ensure_ascii=False)}\n\n"
                        f"PLAN CHECKLIST:\n{self._format_plan_checklist(state)}\n"
                        f"dirty_since_last_test={dirty}.{stall_note}\nContinue remaining steps or call finish_task(summary=..., evidence=[...]).",
                    )
                )

        remaining = [f"{s.id}: {s.title} ({s.status})" for s in state.plan if s.status != "done"]
        explanation = f"Reached {max_turns}-iteration limit; remaining steps: {', '.join(remaining) or 'final verification'}"
        state.transition(TaskStatus.INCOMPLETE, "iteration_cap_incomplete", explanation)
        self.store.save_state(state)
        tracer.record("task_exit", outcome="incomplete", reason="iteration_cap_incomplete", remaining=remaining)
        return self._build_outcome(state, False, remaining or [state.termination_reason], tracer, models_invoked, executed_tools)

    # ------------------------------------------------------------------
    # STRUCTURED DAG EXECUTION LOOP (for explicit workflows / hybrid tasks)
    # ------------------------------------------------------------------
    def _execute_loop(
        self,
        state: TaskState,
        tracer: ExecutionTracer,
        on_progress: ProgressCallback | None = None,
    ) -> RunOutcome:
        cancel_ev = self._cancel_flags.setdefault(state.task_id, threading.Event())
        pause_ev = self._pause_flags.setdefault(state.task_id, threading.Event())
        started = time.monotonic()
        total_iterations = 0
        max_wall_s = float(state.budget.get("max_wall_seconds", 1800.0))
        max_iters = int(state.budget.get("max_iterations", 400))
        checkpoint_on_budget = bool(state.budget.get("checkpoint_on_budget", True))

        while True:
            if cancel_ev.is_set() or state.cancelled:
                state.cancelled = True
                state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled by user.")
                self.store.save_state(state)
                tracer.record("task_cancelled")
                return self._build_outcome(state, False, ["user_cancelled"], tracer)

            if pause_ev.is_set() or state.status == TaskStatus.PAUSED.value:
                if state.status != TaskStatus.PAUSED.value:
                    state.transition(TaskStatus.PAUSED, "user_paused", "Task paused at safe checkpoint.")
                self.store.save_state(state)
                tracer.record("task_paused")
                return self._build_outcome(state, False, ["user_paused"], tracer)

            if time.monotonic() - started > max_wall_s:
                if checkpoint_on_budget:
                    state.transition(TaskStatus.RESUMABLE, "budget_wall_checkpoint", f"Paused cleanly after {max_wall_s:.0f}s budget; resume anytime.")
                else:
                    state.transition(TaskStatus.FAILED, "wall_timeout", f"Exceeded {max_wall_s:.0f}s wall budget.")
                self.store.save_state(state)
                tracer.record("task_budget_wall", elapsed_s=round(time.monotonic() - started, 3))
                return self._build_outcome(state, False, [state.termination_reason], tracer)

            if total_iterations >= max_iters:
                if checkpoint_on_budget:
                    state.transition(TaskStatus.RESUMABLE, "budget_steps_checkpoint", f"Paused cleanly after {max_iters} steps; resume anytime.")
                else:
                    state.transition(TaskStatus.FAILED, "max_steps_reached", f"Exceeded {max_iters} iteration budget.")
                self.store.save_state(state)
                tracer.record("task_budget_steps", steps=total_iterations)
                return self._build_outcome(state, False, [state.termination_reason], tracer)

            if state.status == TaskStatus.BLOCKED.value:
                self.store.save_state(state)
                return self._build_outcome(state, False, [state.termination_reason], tracer)

            next_sub = self._pick_next_subtask(state)
            if next_sub is None:
                incomplete = [s for s in state.plan if s.status != "done"]
                if not incomplete:
                    if self._is_cancelled(state, cancel_ev):
                        state.cancelled = True
                        if state.status != TaskStatus.CANCELLED.value:
                            state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled before verification.")
                        self.store.save_state(state)
                        tracer.record("task_cancelled")
                        return self._build_outcome(state, False, ["user_cancelled"], tracer)
                    state.transition(TaskStatus.VERIFYING)
                    ok, unmet = verify_task_completion(state, self.coding)
                    if ok:
                        if self._is_cancelled(state, cancel_ev):
                            state.cancelled = True
                            if state.status != TaskStatus.CANCELLED.value:
                                state.transition(TaskStatus.CANCELLED, "user_cancelled", "Task cancelled during verification.")
                            self.store.save_state(state)
                            tracer.record("task_cancelled")
                            return self._build_outcome(state, False, ["user_cancelled"], tracer)
                        state.transition(TaskStatus.COMPLETED, "verified_complete", "All subtasks completed and independently verified.")
                        self.store.save_state(state)
                        tracer.record("task_completed", verified=True)
                        return self._build_outcome(state, True, [], tracer)
                    state.transition(TaskStatus.FAILED, "verification_failed", f"Independent verification failed: {'; '.join(unmet)}")
                    self.store.save_state(state)
                    tracer.record("task_verification_failed", unmet=unmet)
                    return self._build_outcome(state, False, unmet, tracer)

                state.transition(TaskStatus.FAILED, "blocked_dependencies", "Remaining subtasks blocked by failed dependencies.")
                self.store.save_state(state)
                tracer.record("task_blocked_dependencies", pending=[s.id for s in incomplete])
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
        op_key = sub.idempotency_key or f"{sub.id}:{sub.action}"
        if not sub.idempotent:
            prior = self.store.get_idempotent_result(state.task_id, op_key)
            if prior is not None:
                sub.status = "done"
                if sub.id not in state.completed_subtasks:
                    state.completed_subtasks.append(sub.id)
                state.tool_results[sub.id] = prior
                self.store.save_state(state)
                tracer.record("subtask_idempotent_skip", subtask_id=sub.id)
                return

        sub.status = "running"
        sub.attempts += 1
        gen_at_start = state.generation_id
        if not sub.idempotent:
            self.store.record_operation_started(state.task_id, op_key, sub.id)
        self.store.save_state(state)
        tracer.record("subtask_start", subtask_id=sub.id, action=sub.action, attempt=sub.attempts)
        if on_progress:
            on_progress("subtask_start", {"subtask_id": sub.id, "title": sub.title, "attempt": sub.attempts})

        mem = WorkingMemory.from_dict(state.working_memory, task_id=state.task_id, user_id=state.user_id, objective=state.objective)

        try:
            self.guard.check_capability(sub.capability)
            if state.generation_id != gen_at_start:
                raise RuntimeError("Stale generation aborted due to user cancellation or redirection.")

            if sub.capability in (Capability.DESKTOP.value, Capability.BROWSER.value) and self.desktop_lease is not None:
                with self.desktop_lease.acquire(state.task_id):
                    result = self._dispatch_action(sub, state)
            else:
                result = self._dispatch_action(sub, state)

            exit_code = result.get("exit_code")
            if result.get("ok") is False or (exit_code is not None and int(exit_code) != 0):
                err_msg = str(result.get("error") or result.get("stderr") or result.get("stdout") or "action failed")
                raise RuntimeError(err_msg)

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
                self.store.record_operation_finished(state.task_id, op_key, result)

            mem.add_observation(f"{sub.id} ({sub.action}): {sub.result_summary}")
            mem.resource_usage["tool_calls"] = int(mem.resource_usage.get("tool_calls", 0)) + 1
            for art in result.get("artifacts", []):
                mem.add_relevant_file(art)
            state.working_memory = mem.to_dict()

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
            tracer.record("subtask_verified", subtask_id=sub.id, summary=sub.result_summary)
            if on_progress:
                on_progress("subtask_done", {"subtask_id": sub.id, "title": sub.title})

        except AuthorizationError as exc:
            err_msg = redact_secrets(str(exc))
            sub.status = "failed"
            state.errors.append(ErrorRecord(timestamp=time.time(), subtask_id=sub.id, failure_class=FailureClass.PERMISSION.value, message=err_msg, recovered=False, strategy="fail_closed"))
            state.transition(TaskStatus.BLOCKED, f"permission_denied:{sub.id}", err_msg)
            self.store.save_state(state)
            tracer.record("subtask_permission_denied", subtask_id=sub.id, error=err_msg)

        except Exception as exc:
            err_msg = redact_secrets(str(exc))
            action_sig = ActionLoopDetector.build_signature(state.task_id, sub.action, sub.params)
            decision = self.recovery.decide(err_msg, attempt=sub.attempts, action_sig=action_sig)
            state.retry_counts[sub.id] = sub.attempts
            state.errors.append(
                ErrorRecord(
                    timestamp=time.time(),
                    subtask_id=sub.id,
                    failure_class=decision.failure_class.value,
                    message=err_msg,
                    recovered=decision.should_retry or decision.should_replan,
                    strategy=decision.strategy,
                )
            )
            mem.record_repair_attempt(sub.id, err_msg, decision.strategy, decision.should_retry or decision.should_replan)
            state.working_memory = mem.to_dict()
            tracer.record("subtask_error", subtask_id=sub.id, failure_class=decision.failure_class.value, strategy=decision.strategy, error=err_msg[:240])

            if decision.should_retry:
                state.transition(TaskStatus.RECOVERING)
                if decision.backoff_s > 0:
                    time.sleep(decision.backoff_s)
                sub.status = "pending"
                state.transition(TaskStatus.RUNNING)
                self.store.save_state(state)
            elif decision.should_replan:
                new_plan = self.planner.replan_on_failure(state, sub, decision.failure_class, err_msg, decision=decision)
                if new_plan != state.plan:
                    state.plan = new_plan
                    state.transition(TaskStatus.REPLANNING)
                    state.transition(TaskStatus.RUNNING)
                    self.store.save_state(state)
                    tracer.record("task_replanned", subtask_id=sub.id, new_len=len(new_plan))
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
            return {"ok": True, "files": idx.files[:200], "symbols": idx.symbols, "languages": idx.languages, "summary": f"Indexed {len(idx.files)} files"}
        if sub.action == "discover_repository":
            disc = self.coding.discover_repository()
            return {"ok": True, **disc.__dict__, "summary": f"Discovered {disc.file_count} files ({', '.join(disc.languages)})"}
        if sub.action == "inspect_ast":
            info = self.coding.inspect_ast(str(p["path"]))
            return {"ok": True, **info, "summary": f"AST inspected {info['file']}"}
        if sub.action == "list_dir":
            entries = self.coding.list_dir(str(p.get("path", ".")))
            return {"ok": True, "entries": entries, "summary": f"Listed {len(entries)} entries"}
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
        if sub.action == "apply_patch":
            out_path = str(self.coding.apply_patch(str(p["path"]), list(p["edits"])))
            return {"ok": True, "path": out_path, "artifacts": [out_path], "summary": f"Patched {out_path}"}
        if sub.action == "validate_syntax":
            ok, msg = self.coding.validate_syntax(str(p["path"]))
            return {"ok": ok, "exit_code": 0 if ok else 1, "error": "" if ok else msg, "summary": msg}
        if sub.action == "install_dependencies":
            res = self.coding.install_dependencies(packages=p.get("packages"))
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout, "stderr": res.stderr, "summary": res.stdout.splitlines()[-1] if res.stdout.strip() else f"exit={res.exit_code}"}
        if sub.action == "run_build":
            res = self.coding.run_build(build_cmd=p.get("build_cmd"))
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout, "stderr": res.stderr, "summary": res.stdout.splitlines()[-1] if res.stdout.strip() else f"exit={res.exit_code}"}
        if sub.action == "run_terminal":
            res = self.coding.run_terminal(str(p["command"]), timeout_s=float(p.get("timeout_s", 120.0)))
            return {"ok": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout, "stderr": res.stderr, "summary": res.stdout.splitlines()[-1] if res.stdout.strip() else f"exit={res.exit_code}"}
        if sub.action == "run_tests":
            res = self.coding.run_tests(test_cmd=p.get("test_cmd"))
            return {"ok": res.passed, "exit_code": res.exit_code, "summary": res.summary, "output": res.output}
        if sub.action == "start_background_process":
            info = self.coding.start_background_process(str(p["command"]))
            return {"ok": info["running"], **info, "summary": f"Started background process {info['pid_key']}"}
        if sub.action == "read_process_output":
            info = self.coding.read_process_output(str(p["pid_key"]))
            return {"ok": True, **info, "summary": f"Read output from {info['pid_key']}"}
        if sub.action == "stop_background_process":
            info = self.coding.stop_background_process(str(p["pid_key"]))
            return {"ok": info.get("stopped", False), **info, "summary": f"Stopped {p['pid_key']}"}
        if sub.action == "verify_local_http":
            return BrowserDiagnostics.verify_local_http(str(p["url"]))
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
        models_invoked: list[str] | None = None,
        executed_tools: list[dict[str, Any]] | None = None,
        answer: str | None = None,
    ) -> RunOutcome:
        pending = [s.id for s in state.plan if s.status != "done"]
        errs = [f"{e.subtask_id}:{e.failure_class}:{e.message}" for e in state.errors[-5:]]
        if verified:
            if state.environment_state.get("mode") == "ai_loop":
                summary = f"Completed and verified in {self.policy.workspace_root}."
            else:
                summary = f"Completed and verified {len(state.completed_subtasks)}/{len(state.plan)} subtasks."
        else:
            summary = (
                f"Stopped ({state.termination_reason or state.status}): "
                f"{state.termination_explanation or len(state.completed_subtasks)}"
            )
        final_ans = (answer if answer is not None else str(state.environment_state.get("final_answer") or "")) if verified else ""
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
            termination_reason=state.termination_reason,
            termination_explanation=state.termination_explanation,
            answer=final_ans,
            models_invoked=list(models_invoked or state.environment_state.get("models_invoked") or []),
            executed_tools=list(executed_tools or state.environment_state.get("executed_tools") or []),
        )
