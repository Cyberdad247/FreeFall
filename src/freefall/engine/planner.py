"""Hierarchical task planner and dynamic replanner for Freefall."""
from __future__ import annotations

import re
from enum import Enum
from typing import Any

from freefall.engine.recovery import FailureClass
from freefall.engine.security import sanitize_untrusted_text
from freefall.engine.state import SubtaskRecord, TaskState


class Capability(str, Enum):
    DESKTOP = "desktop"
    BROWSER = "browser"
    CODING = "coding"
    TERMINAL = "terminal"
    FILESYSTEM = "filesystem"
    RESEARCH = "research"
    DOCUMENT = "document"
    DATA = "data"
    VERIFICATION = "verification"
    RECOVERY = "recovery"


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return cleaned[:24] or "step"


class HierarchicalPlanner:
    """Decomposes objectives into verifiable SubtaskRecord DAGs and replans on failure."""

    def build_plan(
        self,
        objective: str,
        context: dict[str, Any] | None = None,
    ) -> list[SubtaskRecord]:
        ctx = context or {}
        clean_obj = sanitize_untrusted_text(objective.strip())
        low = clean_obj.lower()

        # Explicit pre-structured steps passed by caller or orchestrator
        if isinstance(ctx.get("explicit_subtasks"), list) and ctx["explicit_subtasks"]:
            subtasks: list[SubtaskRecord] = []
            for idx, item in enumerate(ctx["explicit_subtasks"], start=1):
                sid = str(item.get("id") or f"s{idx}")
                subtasks.append(
                    SubtaskRecord(
                        id=sid,
                        title=str(item.get("title") or f"Subtask {idx}"),
                        capability=str(item.get("capability") or Capability.CODING.value),
                        action=str(item.get("action") or "noop"),
                        params=dict(item.get("params") or {}),
                        depends_on=list(item.get("depends_on") or []),
                        expected_outcome=str(item.get("expected_outcome") or "Subtask succeeds"),
                        acceptance_criteria=dict(item.get("acceptance_criteria") or {}),
                        idempotent=bool(item.get("idempotent", True)),
                        idempotency_key=str(item.get("idempotency_key") or f"{sid}:{item.get('action', 'noop')}"),
                    )
                )
            return subtasks

        # Browser workflows (check before coding so "open website" doesn't route to coding)
        if any(kw in low for kw in ("open website", "browser", "chrome", "url", "http", "navigate", "search web", "gmail", "email")):
            return self._plan_browser_task(clean_obj, ctx)

        # Coding / repository / debugging / build / test objectives
        if any(
            kw in low
            for kw in (
                "build",
                "full-stack",
                "fullstack",
                "web app",
                "code",
                "refactor",
                "debug",
                "fix bug",
                "fix error",
                "test",
                "pytest",
                "npm",
                "git",
                "syntax",
                "compile",
                "script",
                "api",
                "endpoint",
                "app",
            )
        ) and not any(kw in low for kw in ("open chrome", "open youtube", "browse to")):
            return self._plan_coding_task(clean_obj, ctx)

        # Filesystem operations
        if ctx.get("target_file") or any(kw in low for kw in ("file", "folder", "directory", "organize", "rename", "move", "create", "read")):
            return self._plan_filesystem_task(clean_obj, ctx)

        # Data analysis / document processing
        if any(kw in low for kw in ("csv", "json", "analyze data", "report", "document", "summarize", "spreadsheet")):
            return self._plan_data_or_doc_task(clean_obj, ctx)

        # Research
        if any(kw in low for kw in ("research", "compare", "find info", "lookup")):
            return [
                SubtaskRecord(
                    id="s1",
                    title="Gather research sources",
                    capability=Capability.RESEARCH.value,
                    action="research_query",
                    params={"query": clean_obj},
                    depends_on=[],
                    expected_outcome="Relevant facts gathered",
                    acceptance_criteria={"non_empty": True},
                    idempotent=True,
                    idempotency_key="s1:research_query",
                ),
                SubtaskRecord(
                    id="s2",
                    title="Verify findings",
                    capability=Capability.VERIFICATION.value,
                    action="verify_summary",
                    params={"objective": clean_obj},
                    depends_on=["s1"],
                    expected_outcome="Verified answer ready",
                    acceptance_criteria={"non_empty": True},
                    idempotent=True,
                    idempotency_key="s2:verify_summary",
                ),
            ]

        # Default: Desktop interaction with verification
        return [
            SubtaskRecord(
                id="s1",
                title=f"Execute desktop task: {_slug(clean_obj)}",
                capability=Capability.DESKTOP.value,
                action="desktop_execute",
                params={"objective": clean_obj},
                depends_on=[],
                expected_outcome="Desktop task executed",
                acceptance_criteria={"non_empty": True},
                idempotent=False,
                idempotency_key=f"s1:desktop:{_slug(clean_obj)}",
            ),
            SubtaskRecord(
                id="s2",
                title="Verify desktop state",
                capability=Capability.VERIFICATION.value,
                action="desktop_verify",
                params={"objective": clean_obj},
                depends_on=["s1"],
                expected_outcome="Desktop state matches objective",
                acceptance_criteria={"non_empty": True},
                idempotent=True,
                idempotency_key="s2:desktop_verify",
            ),
        ]

    def _plan_coding_task(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        target_file = ctx.get("target_file")
        test_cmd = ctx.get("test_cmd")
        steps: list[SubtaskRecord] = [
            SubtaskRecord(
                id="s1",
                title="Index codebase and inspect context",
                capability=Capability.CODING.value,
                action="index_codebase",
                params={},
                depends_on=[],
                expected_outcome="Repository files indexed",
                acceptance_criteria={"non_empty": True},
                idempotent=True,
                idempotency_key="s1:index_codebase",
            )
        ]
        prev = "s1"
        if target_file and ctx.get("content") is not None:
            steps.append(
                SubtaskRecord(
                    id="s2",
                    title=f"Write {target_file}",
                    capability=Capability.CODING.value,
                    action="write_file",
                    params={"path": target_file, "content": ctx["content"]},
                    depends_on=[prev],
                    expected_outcome=f"{target_file} written",
                    acceptance_criteria={"file_exists": target_file},
                    idempotent=True,
                    idempotency_key=f"s2:write:{target_file}",
                )
            )
            prev = "s2"
            if str(target_file).endswith(".py"):
                steps.append(
                    SubtaskRecord(
                        id="s3",
                        title=f"Validate syntax for {target_file}",
                        capability=Capability.CODING.value,
                        action="validate_syntax",
                        params={"path": target_file},
                        depends_on=[prev],
                        expected_outcome="Syntax valid",
                        acceptance_criteria={"exit_code": 0},
                        idempotent=True,
                        idempotency_key=f"s3:syntax:{target_file}",
                    )
                )
                prev = "s3"
        elif target_file and ctx.get("target") is not None and ctx.get("replacement") is not None:
            steps.append(
                SubtaskRecord(
                    id="s2",
                    title=f"Edit {target_file}",
                    capability=Capability.CODING.value,
                    action="edit_file",
                    params={"path": target_file, "target": ctx["target"], "replacement": ctx["replacement"]},
                    depends_on=[prev],
                    expected_outcome=f"{target_file} updated",
                    acceptance_criteria={"file_exists": target_file},
                    idempotent=False,
                    idempotency_key=f"s2:edit:{target_file}",
                )
            )
            prev = "s2"

        if test_cmd or "test" in objective.lower() or "build" in objective.lower() or "debug" in objective.lower():
            steps.append(
                SubtaskRecord(
                    id=f"s{len(steps) + 1}",
                    title="Run tests and verify build",
                    capability=Capability.TERMINAL.value,
                    action="run_tests",
                    params={"test_cmd": test_cmd} if test_cmd else {},
                    depends_on=[prev],
                    expected_outcome="All tests pass",
                    acceptance_criteria={"exit_code": 0},
                    idempotent=True,
                    idempotency_key=f"s{len(steps) + 1}:run_tests",
                )
            )
        return steps

    def _plan_filesystem_task(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        target_file = ctx.get("target_file")
        if target_file and ctx.get("content") is not None:
            return [
                SubtaskRecord(
                    id="s1",
                    title=f"Write file {target_file}",
                    capability=Capability.FILESYSTEM.value,
                    action="write_file",
                    params={"path": target_file, "content": ctx["content"]},
                    depends_on=[],
                    expected_outcome="File created",
                    acceptance_criteria={"file_exists": target_file},
                    idempotent=True,
                    idempotency_key=f"s1:write:{target_file}",
                ),
                SubtaskRecord(
                    id="s2",
                    title=f"Read back {target_file}",
                    capability=Capability.FILESYSTEM.value,
                    action="read_file",
                    params={"path": target_file},
                    depends_on=["s1"],
                    expected_outcome="File readable",
                    acceptance_criteria={"non_empty": True},
                    idempotent=True,
                    idempotency_key=f"s2:read:{target_file}",
                ),
            ]
        return [
            SubtaskRecord(
                id="s1",
                title="Inspect workspace files",
                capability=Capability.FILESYSTEM.value,
                action="index_codebase",
                params={},
                depends_on=[],
                expected_outcome="Files listed",
                acceptance_criteria={"non_empty": True},
                idempotent=True,
                idempotency_key="s1:index_codebase",
            )
        ]

    def _plan_data_or_doc_task(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        return [
            SubtaskRecord(
                id="s1",
                title="Process data/document input",
                capability=Capability.DATA.value,
                action="process_data",
                params={"objective": objective, **({"path": ctx["target_file"]} if ctx.get("target_file") else {})},
                depends_on=[],
                expected_outcome="Data processed",
                acceptance_criteria={"non_empty": True},
                idempotent=True,
                idempotency_key="s1:process_data",
            )
        ]

    def _plan_browser_task(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        return [
            SubtaskRecord(
                id="s1",
                title="Execute browser workflow",
                capability=Capability.BROWSER.value,
                action="browser_execute",
                params={"objective": objective, "url": ctx.get("url", "")},
                depends_on=[],
                expected_outcome="Browser workflow completed",
                acceptance_criteria={"non_empty": True},
                idempotent=False,
                idempotency_key=f"s1:browser:{_slug(objective)}",
            ),
            SubtaskRecord(
                id="s2",
                title="Verify browser state",
                capability=Capability.VERIFICATION.value,
                action="browser_verify",
                params={"objective": objective},
                depends_on=["s1"],
                expected_outcome="Browser state verified",
                acceptance_criteria={"non_empty": True},
                idempotent=True,
                idempotency_key="s2:browser_verify",
            ),
        ]

    def replan_on_failure(
        self,
        state: TaskState,
        failed_subtask: SubtaskRecord,
        failure_class: FailureClass,
        error_msg: str,
    ) -> list[SubtaskRecord]:
        """Dynamically insert recovery or fallback subtasks when a step fails."""
        new_plan = list(state.plan)
        idx = next((i for i, s in enumerate(new_plan) if s.id == failed_subtask.id), len(new_plan) - 1)

        if failed_subtask.action == "run_tests" and failure_class in (
            FailureClass.TOOL,
            FailureClass.ENVIRONMENTAL,
        ):
            diag_id = f"{failed_subtask.id}_diag"
            if not any(s.id == diag_id for s in new_plan):
                diag_step = SubtaskRecord(
                    id=diag_id,
                    title=f"Diagnose failure in {failed_subtask.title}",
                    capability=Capability.RECOVERY.value,
                    action="diagnose_runtime_error",
                    params={"output": error_msg},
                    depends_on=list(failed_subtask.depends_on),
                    expected_outcome="Root cause diagnosed",
                    acceptance_criteria={"non_empty": True},
                    idempotent=True,
                    idempotency_key=f"{diag_id}:diag",
                )
                failed_subtask.status = "pending"
                failed_subtask.depends_on = [diag_id]
                new_plan.insert(idx, diag_step)
                return new_plan

        if failure_class == FailureClass.ENVIRONMENTAL and failed_subtask.capability == Capability.BROWSER.value:
            # Fallback to desktop/browser refresh step
            refresh_id = f"{failed_subtask.id}_refresh"
            if not any(s.id == refresh_id for s in new_plan):
                refresh_step = SubtaskRecord(
                    id=refresh_id,
                    title="Refresh environment state",
                    capability=Capability.RECOVERY.value,
                    action="refresh_environment",
                    params={"reason": error_msg[:200]},
                    depends_on=list(failed_subtask.depends_on),
                    expected_outcome="Environment refreshed",
                    acceptance_criteria={"non_empty": True},
                    idempotent=True,
                    idempotency_key=f"{refresh_id}:refresh",
                )
                failed_subtask.status = "pending"
                failed_subtask.depends_on = [refresh_id]
                new_plan.insert(idx, refresh_step)
                return new_plan

        return new_plan
