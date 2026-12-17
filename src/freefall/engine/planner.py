"""Intent-aware hierarchical planner, requirement extractor, and dynamic workspace resolver."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from .coding import CodingEngine, RepoDiscovery
from .recovery import FailureClass, RecoveryDecision
from .security import sanitize_untrusted_text
from .state import SubtaskRecord, TaskState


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


@dataclass
class IntentAnalysis:
    primary_domain: str  # coding | fullstack | website | data | filesystem | browser | desktop | research | multi_app | hybrid_parallel
    requires_repo_inspection: bool
    requires_tests: bool
    requires_build: bool
    suggested_budget_profile: str
    inferred_artifacts: list[str] = field(default_factory=list)
    ambiguities: list[str] = field(default_factory=list)


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return cleaned[:24] or "project"


def resolve_task_workspace(
    objective: str,
    explicit_workspace: Path | None = None,
    install_repo_dir: Path | None = None,
    projects_base: Path | None = None,
) -> Path:
    """Select an isolated project directory instead of clobbering the FreeFall install repo."""
    if explicit_workspace is not None:
        p = Path(explicit_workspace).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    low = objective.lower()
    if install_repo_dir is not None and any(
        k in low for k in ("freefall", "this repo", "this repository", "existing repository", "existing project")
    ):
        return install_repo_dir.resolve()

    base = projects_base or (Path.home() / "FreefallWorkspaces")
    ws = (base / f"{_slug(objective)}_{uuid.uuid4().hex[:6]}").resolve()
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def extract_requirements(objective: str) -> list[str]:
    """Translate a natural-language objective into explicit verification requirements."""
    low = objective.lower()
    reqs: list[str] = ["Core requested functionality must be implemented in non-placeholder code."]
    if any(k in low for k in ("gui", "tkinter", "desktop app", "interface")):
        reqs.append("GUI implementation must import/define real UI components and pass headless/syntax validation.")
    if any(k in low for k in ("react", "frontend", "website", "portfolio", "html", "responsive", "expense tracker")):
        reqs.append("Frontend source files (HTML/CSS/JS or React/JSX) must exist with working UI logic and pass build/render checks.")
    if any(k in low for k in ("database", "sqlite", "postgres", "persistence", "crud", "storage")):
        reqs.append("Data persistence layer must store and retrieve records across operations and pass tests.")
    if any(k in low for k in ("auth", "login", "authentication", "password", "signup")):
        reqs.append("Authentication logic (password hashing / validation) must be implemented and tested.")
    if any(k in low for k in ("api", "server", "backend", "full-stack", "fullstack", "endpoint")):
        reqs.append("Server/API endpoints must respond cleanly and pass integration tests.")
    if any(k in low for k in ("test", "pytest", "calculator", "build", "fix", "bug", "debug", "python", "app", "application")):
        reqs.append("Automated tests and build/syntax checks must execute after the final code edit and exit with code 0.")
    return reqs


def analyze_intent(objective: str, repo: RepoDiscovery | None = None) -> IntentAnalysis:
    low = objective.lower()
    has_coding = any(k in low for k in (
        "application", "app", "website", "portfolio", "full-stack", "fullstack", "frontend", "backend",
        "api", "database", "auth", "python", "javascript", "typescript", "react", "calculator", "expense tracker",
        "bug", "fix", "refactor", "test", "pytest", "build", "compile", "script", "code", "repository", "repo", "server",
    ))
    has_data = any(k in low for k in ("csv", "analyze", "analysis", "report", "dataset", "spreadsheet", "json"))
    has_browser = any(k in low for k in ("open website", "browser", "chrome", "navigate", "url", "http", "gmail", "email"))
    has_desktop = any(k in low for k in ("notepad", "editor", "window", "click", "desktop")) or ("open " in low and not has_browser)
    has_research = any(k in low for k in ("research", "documentation", "docs", "compare", "lookup"))
    has_parallel = any(k in low for k in ("simultaneously", "while ", "at the same time", "concurrently"))

    if has_research and has_coding and has_parallel:
        return IntentAnalysis("hybrid_parallel", True, True, False, "extended_coding")
    if has_browser and (has_desktop or any(k in low for k in ("filesystem", "file", "editor"))):
        return IntentAnalysis("multi_app", False, False, False, "medium")
    if any(k in low for k in ("full-stack", "fullstack", "database", "authentication")):
        return IntentAnalysis("fullstack", bool(repo and repo.file_count > 0), True, True, "extended_coding")
    if any(k in low for k in ("portfolio", "responsive", "website", "frontend", "react", "html", "contact form")) and not has_browser:
        return IntentAnalysis("website", bool(repo and repo.file_count > 0), True, True, "extended_coding")
    if has_data and not any(k in low for k in ("full-stack", "portfolio", "website", "react")):
        return IntentAnalysis("data", bool(repo and repo.file_count > 0), True, False, "medium")
    if has_coding and not has_browser:
        return IntentAnalysis(
            "coding",
            True,
            True,
            any(k in low for k in ("build", "compile", "app", "website", "full-stack", "react")),
            "extended_coding" if any(k in low for k in ("long-running", "full-stack", "build", "create", "react")) else "medium",
        )
    if any(k in low for k in ("file", "folder", "directory", "organize", "rename", "move", "create", "read")):
        return IntentAnalysis("filesystem", False, False, False, "medium")
    if has_browser:
        return IntentAnalysis("browser", False, False, False, "interactive")
    if has_research:
        return IntentAnalysis("research", False, False, False, "medium")
    return IntentAnalysis("desktop", False, False, False, "interactive")


class HierarchicalPlanner:
    """Produces DAG plans when explicit subtasks are given, or investigation/verification scaffolding (zero canned apps)."""

    def __init__(self, model_plan_fn: Callable[[str, dict[str, Any]], list[dict[str, Any]]] | None = None) -> None:
        self.model_plan_fn = model_plan_fn

    def build_plan(
        self,
        objective: str,
        context: dict[str, Any] | None = None,
        coding: CodingEngine | None = None,
    ) -> list[SubtaskRecord]:
        ctx = dict(context or {})
        clean_obj = sanitize_untrusted_text(objective.strip())

        if isinstance(ctx.get("explicit_subtasks"), list) and ctx["explicit_subtasks"]:
            return self._validate_dag(self._from_dicts(ctx["explicit_subtasks"]))

        repo: RepoDiscovery | None = None
        if coding is not None:
            try:
                repo = coding.discover_repository()
            except Exception:
                repo = None

        if self.model_plan_fn is not None:
            try:
                raw_steps = self.model_plan_fn(clean_obj, {"repo": repo.__dict__ if repo else {}, **ctx})
                if isinstance(raw_steps, list) and raw_steps:
                    return self._validate_dag(self._from_dicts(raw_steps))
            except Exception:
                pass

        intent = analyze_intent(clean_obj, repo=repo)
        if ctx.get("target_file") and intent.primary_domain == "desktop":
            intent.primary_domain = "filesystem"

        if intent.primary_domain == "filesystem" and ctx.get("target_file") and ctx.get("content") is not None:
            tf = str(ctx["target_file"])
            return [
                SubtaskRecord("s1", f"Write file {tf}", Capability.FILESYSTEM.value, "write_file", {"path": tf, "content": ctx["content"]}, [], "File created", {"file_exists": tf}, idempotency_key=f"s1:write:{tf}"),
                SubtaskRecord("s2", f"Read back {tf}", Capability.FILESYSTEM.value, "read_file", {"path": tf}, ["s1"], "File readable", {"non_empty": True}, idempotency_key=f"s2:read:{tf}"),
            ]

        if intent.primary_domain == "coding" and ctx.get("target_file") and ctx.get("target") is not None and ctx.get("replacement") is not None:
            tf = str(ctx["target_file"])
            steps = [
                SubtaskRecord("s1", "Inspect repository", Capability.CODING.value, "index_codebase", {}, [], "Repository indexed", {"non_empty": True}),
                SubtaskRecord("s2", f"Edit {tf}", Capability.CODING.value, "edit_file", {"path": tf, "target": ctx["target"], "replacement": ctx["replacement"]}, ["s1"], f"{tf} updated", {"file_exists": tf}, idempotent=False),
                SubtaskRecord("s3", "Run tests", Capability.TERMINAL.value, "run_tests", {"test_cmd": ctx.get("test_cmd")}, ["s2"], "Tests pass", {"exit_code": 0}),
            ]
            return self._validate_dag(steps)

        if intent.primary_domain == "hybrid_parallel":
            return [
                SubtaskRecord("s1", "Research project documentation", Capability.RESEARCH.value, "research_query", {"query": clean_obj}, [], "Docs gathered", {"non_empty": True}),
                SubtaskRecord("s2", "Run existing test suite", Capability.TERMINAL.value, "run_tests", {}, [], "Tests executed", {"exit_code": 0}),
                SubtaskRecord("s3", "Verify combined outcomes", Capability.VERIFICATION.value, "verify_summary", {"objective": clean_obj}, ["s1", "s2"], "Verified", {"non_empty": True}),
            ]

        if intent.primary_domain == "multi_app":
            return [
                SubtaskRecord("s1", "Execute browser step", Capability.BROWSER.value, "browser_execute", {"objective": clean_obj, "url": ctx.get("url", "")}, [], "Browser done", {"non_empty": True}, idempotent=False),
                SubtaskRecord("s2", "Execute desktop editor step", Capability.DESKTOP.value, "desktop_execute", {"objective": clean_obj}, ["s1"], "Desktop done", {"non_empty": True}, idempotent=False),
                SubtaskRecord("s3", "Verify workspace files", Capability.FILESYSTEM.value, "index_codebase", {}, ["s2"], "Verified", {"non_empty": True}),
            ]

        if intent.primary_domain == "browser":
            return [
                SubtaskRecord("s1", "Execute browser workflow", Capability.BROWSER.value, "browser_execute", {"objective": clean_obj, "url": ctx.get("url", "")}, [], "Browser workflow completed", {"non_empty": True}, idempotent=False),
                SubtaskRecord("s2", "Verify browser state", Capability.VERIFICATION.value, "browser_verify", {"objective": clean_obj}, ["s1"], "Browser verified", {"non_empty": True}),
            ]

        if intent.primary_domain == "research":
            return [
                SubtaskRecord("s1", "Gather research sources", Capability.RESEARCH.value, "research_query", {"query": clean_obj}, [], "Facts gathered", {"non_empty": True}),
                SubtaskRecord("s2", "Verify findings", Capability.VERIFICATION.value, "verify_summary", {"objective": clean_obj}, ["s1"], "Verified", {"non_empty": True}),
            ]

        if intent.primary_domain == "desktop":
            return [
                SubtaskRecord("s1", f"Execute desktop task: {_slug(clean_obj)}", Capability.DESKTOP.value, "desktop_execute", {"objective": clean_obj}, [], "Desktop task executed", {"non_empty": True}, idempotent=False),
                SubtaskRecord("s2", "Verify desktop state", Capability.VERIFICATION.value, "desktop_verify", {"objective": clean_obj}, ["s1"], "Desktop verified", {"non_empty": True}),
            ]

        # Open-ended coding / data / website / fullstack tasks require the iterative AI coding loop (zero hardcoded apps)
        return [
            SubtaskRecord("s1", "Inspect repository environment", Capability.CODING.value, "index_codebase", {}, [], "Workspace inspected", {"non_empty": True}),
        ]

    @staticmethod
    def _from_dicts(items: list[dict[str, Any]]) -> list[SubtaskRecord]:
        out: list[SubtaskRecord] = []
        for idx, item in enumerate(items, start=1):
            sid = str(item.get("id") or f"s{idx}")
            out.append(SubtaskRecord(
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
                risk_classification=str(item.get("risk_classification") or "low"),
            ))
        return out

    @staticmethod
    def _validate_dag(steps: list[SubtaskRecord]) -> list[SubtaskRecord]:
        ids = {s.id for s in steps}
        for s in steps:
            s.depends_on = [d for d in s.depends_on if d in ids and d != s.id]
        return steps

    def replan_on_failure(
        self,
        state: TaskState,
        failed_subtask: SubtaskRecord,
        failure_class: FailureClass,
        error_msg: str,
        decision: RecoveryDecision | None = None,
    ) -> list[SubtaskRecord]:
        new_plan = list(state.plan)
        idx = next((i for i, s in enumerate(new_plan) if s.id == failed_subtask.id), len(new_plan) - 1)

        if decision and decision.corrective_action == "install_dependencies":
            fix_id = f"{failed_subtask.id}_install"
            if not any(s.id == fix_id for s in new_plan):
                fix_step = SubtaskRecord(
                    id=fix_id,
                    title=f"Install missing dependency for {failed_subtask.title}",
                    capability=Capability.TERMINAL.value,
                    action="install_dependencies",
                    params=dict(decision.corrective_params),
                    depends_on=list(failed_subtask.depends_on),
                    expected_outcome="Dependency installed",
                    acceptance_criteria={"exit_code": 0},
                    idempotency_key=f"{fix_id}:install",
                )
                failed_subtask.status = "pending"
                failed_subtask.depends_on = [fix_id]
                new_plan.insert(idx, fix_step)
                return new_plan

        if failed_subtask.action in ("run_tests", "run_build") and failure_class in (FailureClass.TOOL, FailureClass.ENVIRONMENTAL):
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
                    idempotency_key=f"{diag_id}:diag",
                )
                failed_subtask.status = "pending"
                failed_subtask.depends_on = [diag_id]
                new_plan.insert(idx, diag_step)
                return new_plan

        if decision and decision.corrective_action == "refresh_environment":
            refresh_id = f"{failed_subtask.id}_refresh"
            if not any(s.id == refresh_id for s in new_plan):
                refresh_step = SubtaskRecord(
                    id=refresh_id,
                    title="Refresh environment & observation",
                    capability=Capability.RECOVERY.value,
                    action="refresh_environment",
                    params={"reason": error_msg[:200]},
                    depends_on=list(failed_subtask.depends_on),
                    expected_outcome="Environment refreshed",
                    acceptance_criteria={"non_empty": True},
                    idempotency_key=f"{refresh_id}:refresh",
                )
                failed_subtask.status = "pending"
                failed_subtask.depends_on = [refresh_id]
                new_plan.insert(idx, refresh_step)
                return new_plan

        return new_plan
