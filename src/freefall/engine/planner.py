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
    capabilities: list[str] = field(default_factory=list)
    intent_kind: str = "general"  # conversation | programming_qa | algorithm | code_generation | repo_modification | fullstack | debugging_testing | browser_automation | computer_control | research | document_file | multi_domain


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
        k in low for k in ("freefall", "this repo", "this repository")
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
    if any(k in low for k in ("browser", "chrome", "open it in", "verify in browser", "playwright", "dom")) and any(
        k in low for k in ("react", "website", "frontend", "html", "web app", "full-stack", "fullstack")
    ):
        reqs.append("Frontend/local server must be verified in a real browser (DOM/render/console/network checks).")
    if any(k in low for k in ("test", "pytest", "calculator", "build", "fix", "bug", "debug", "python", "app", "application")):
        reqs.append("Automated tests and build/syntax checks must execute after the final code edit and exit with code 0.")
    return reqs


_SCREEN_TARGET_RE = re.compile(
    r"\b(?:on\s+(?:my\s+|the\s+)?screen|on[- ]screen|in\s+(?:the\s+)?browser|"
    r"in\s+chrome|in\s+edge|in\s+firefox|in\s+vs\s*code|in\s+vscode|"
    r"leetcode|hackerrank|nxtwave|codechef|codeforces|codesandbox|replit|codepen)\b|"
    r"\b(?:open|launch|switch\s+to|focus)\s+(?:the\s+)?(?:vs\s*code|vscode|visual\s+studio\s+code|notepad|terminal|powershell|cmd|chrome|edge|firefox|calculator|paint|explorer|excel|word|figma|photoshop|spotify|discord|whatsapp)\b",
    re.I,
)
_DEICTIC_SCREEN_WORK_RE = re.compile(
    r"\b(?:this|the|current)\s+(?:coding\s+)?(?:question|problem|challenge|exercise|"
    r"assessment|quiz|code|snippet|program|editor|tab|page)\b",
    re.I,
)
_LOCAL_REPO_OR_BUILD_RE = re.compile(
    r"\b(?:this\s+(?:repo|repository|project|codebase|app|application)|"
    r"existing\s+(?:repo|repository|project|codebase)|freefall|"
    r"create|build|scaffold|make\s+a\b|write\s+a\b)\b|"
    r"\.(?:py|js|ts|jsx|tsx|java|cpp|c|cs|go|rs|html|css|sql)\b|[/\\]",
    re.I,
)


def is_on_screen_coding_task(objective: str) -> bool:
    """True when the objective refers to a coding task visible on screen (browser/IDE)
    rather than building or modifying a local workspace/repository."""
    low = objective.lower()
    is_local_build = any(
        w in low
        for w in ("this repo", "this repository", "existing project", "freefall", "build ", "create ", "generate ", "scaffold ", "develop ")
    )
    if _SCREEN_TARGET_RE.search(low) and not is_local_build:
        return True
    if _DEICTIC_SCREEN_WORK_RE.search(low) and not _LOCAL_REPO_OR_BUILD_RE.search(low):
        return True
    return False


_CONVERSATION_RE = re.compile(
    r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks?|thank\s+you|who\s+are\s+you|what\s+can\s+you\s+do)\b[!?. ]*$",
    re.I,
)
_QA_EXPLAIN_RE = re.compile(
    r"^\s*(?:explain|what\s+(?:is|are)|how\s+(?:does|do|to)|compare|describe|why\s+(?:does|is)|"
    r"show\s+(?:an?\s+)?example|give\s+(?:an?\s+)?example|demonstrate|walk\s+through)\b",
    re.I,
)


def analyze_intent(objective: str, repo: RepoDiscovery | None = None) -> IntentAnalysis:
    low = objective.lower()
    if _CONVERSATION_RE.search(low):
        return IntentAnalysis(
            "research", False, False, False, "interactive",
            capabilities=["research"], intent_kind="conversation",
        )
    if is_on_screen_coding_task(objective):
        is_web = any(
            k in low
            for k in (
                "browser", "chrome", "edge", "firefox", "tab", "page",
                "leetcode", "hackerrank", "nxtwave", "codechef", "codeforces",
                "codesandbox", "replit", "codepen", "url", "http",
            )
        )
        return IntentAnalysis(
            "browser" if is_web else "desktop",
            False,
            False,
            False,
            "interactive",
            capabilities=["browser", "desktop"] if is_web else ["desktop"],
            intent_kind="browser_automation" if is_web else "computer_control",
        )
    has_coding = any(k in low for k in (
        "application", "app", "portfolio", "full-stack", "fullstack", "frontend", "backend",
        "api", "database", "auth", "python", "javascript", "typescript", "react", "next.js", "nextjs",
        "calculator", "expense tracker", "java", "c++", "csharp", "rust", "golang", "sql",
        "recursion", "factorial", "algorithm", "code", "coding", "bug", "fix", "refactor",
        "test", "pytest", "build", "compile", "script", "repository", "repo", "server",
    )) or bool(re.search(r"\b\w+\.(?:py|js|ts|jsx|tsx|java|cpp|c|cs|rs|go)\b", low))
    has_data = any(k in low for k in ("csv", "analyze", "analysis", "report", "dataset", "spreadsheet", "json"))
    has_browser = any(k in low for k in ("open website", "browser", "chrome", "edge", "navigate", "url", "http", "gmail", "email", "open it in"))
    has_desktop = any(k in low for k in ("notepad", "editor", "window", "click", "desktop")) or ("open " in low and not has_browser)
    has_research = any(k in low for k in ("research", "documentation", "docs", "compare", "lookup"))
    has_parallel = any(k in low for k in ("simultaneously", "while ", "at the same time", "concurrently"))

    if has_research and has_coding and has_parallel:
        return IntentAnalysis(
            "hybrid_parallel", True, True, False, "extended_coding",
            capabilities=["research", "coding", "terminal"], intent_kind="multi_domain",
        )
    if any(k in low for k in ("full-stack", "fullstack", "database", "authentication")):
        caps = ["coding", "terminal"] + (["browser"] if has_browser else [])
        return IntentAnalysis(
            "fullstack", bool(repo and repo.file_count > 0), True, True, "extended_coding",
            capabilities=caps, intent_kind="multi_domain" if has_browser else "fullstack",
        )
    if any(k in low for k in ("portfolio", "responsive", "website", "frontend", "react", "next.js", "nextjs", "html", "contact form")) and (
        not has_browser or any(v in low for v in ("build", "create", "make", "write", "generate", "implement", "develop", "design", "scaffold"))
    ):
        caps = ["coding", "terminal"] + (["browser"] if has_browser else [])
        return IntentAnalysis(
            "website", bool(repo and repo.file_count > 0), True, True, "extended_coding",
            capabilities=caps, intent_kind="multi_domain" if has_browser else "code_generation",
        )
    if has_browser and has_coding:
        return IntentAnalysis(
            "coding", True, True, any(k in low for k in ("build", "compile", "app", "server")), "extended_coding",
            capabilities=["coding", "terminal", "browser"], intent_kind="multi_domain",
        )
    if has_browser and (has_desktop or any(k in low for k in ("filesystem", "file", "editor"))):
        return IntentAnalysis(
            "multi_app", False, False, False, "medium",
            capabilities=["browser", "desktop"], intent_kind="multi_domain",
        )
    if has_data and not any(k in low for k in ("full-stack", "portfolio", "website", "react")):
        return IntentAnalysis(
            "data", bool(repo and repo.file_count > 0), True, False, "medium",
            capabilities=["data", "coding"], intent_kind="research",
        )
    if has_coding and not has_browser:
        is_qa = bool(_QA_EXPLAIN_RE.search(low) and not any(w in low for w in ("create", "build", "fix", "repo", "file", "app", "pytest")))
        is_algo = any(w in low for w in ("algorithm", "leetcode", "intervals", "palindrome", "dynamic programming", "binary search", "graph"))
        is_debug = any(w in low for w in ("bug", "fix", "broken", "repair", "debug", "failing"))
        is_repo = bool(repo and repo.file_count > 0) or any(w in low for w in ("repository", "repo", "existing", "this project", "multi-file"))
        kind = "programming_qa" if is_qa else ("algorithm" if is_algo else ("debugging_testing" if is_debug else ("repo_modification" if is_repo else "code_generation")))
        return IntentAnalysis(
            "coding",
            not is_qa,
            not is_qa,
            any(k in low for k in ("build", "compile", "app", "website", "full-stack", "react")),
            "interactive" if is_qa else ("extended_coding" if any(k in low for k in ("long-running", "full-stack", "build", "create", "react")) else "medium"),
            capabilities=["coding"] if is_qa else ["coding", "terminal"],
            intent_kind=kind,
        )
    if any(k in low for k in ("file", "folder", "directory", "organize", "rename", "move", "create", "read")):
        return IntentAnalysis(
            "filesystem", False, False, False, "medium",
            capabilities=["filesystem"], intent_kind="document_file",
        )
    if has_browser:
        return IntentAnalysis(
            "browser", False, False, False, "interactive",
            capabilities=["browser"], intent_kind="browser_automation",
        )
    if has_research:
        return IntentAnalysis(
            "research", False, False, False, "medium",
            capabilities=["research"], intent_kind="research",
        )
    return IntentAnalysis(
        "desktop", False, False, False, "interactive",
        capabilities=["desktop"], intent_kind="computer_control",
    )


_VALID_DOMAINS = frozenset({
    "coding", "fullstack", "website", "data", "filesystem",
    "browser", "desktop", "research", "multi_app", "hybrid_parallel",
})


def classify_intent_with_router(
    objective: str,
    router: Any | None = None,
    repo: RepoDiscovery | None = None,
) -> IntentAnalysis:
    """Context-aware, model-assisted intent classification with deterministic fallback."""
    base = analyze_intent(objective, repo=repo)
    if router is None:
        return base
    # Fast deterministic path for unambiguous greetings or explicit screen tasks
    if base.intent_kind == "conversation" or is_on_screen_coding_task(objective):
        return base
    try:
        repo_hint = f"Repo files={repo.file_count}, langs={repo.languages}" if repo else "No pre-inspected repo"
        prompt = (
            "Classify the user request into a structured JSON intent object.\n"
            f"Request: {sanitize_untrusted_text(objective)}\n"
            f"Context: {repo_hint}\n"
            "Return ONLY JSON: "
            '{"primary_domain":"coding|fullstack|website|data|filesystem|browser|desktop|research|multi_app|hybrid_parallel",'
            '"intent_kind":"conversation|programming_qa|algorithm|code_generation|repo_modification|fullstack|debugging_testing|browser_automation|computer_control|research|document_file|multi_domain",'
            '"capabilities":["coding|terminal|browser|desktop|filesystem|research|data"],'
            '"requires_tests":true|false,"requires_build":true|false}'
        )
        ok, parsed, _resp = router.call_json(
            "intent",
            [("system", "Return ONLY valid JSON classifying the request."), ("user", prompt)],
            max_tokens=300,
        )
        if ok and isinstance(parsed, dict):
            dom = str(parsed.get("primary_domain") or base.primary_domain)
            if dom not in _VALID_DOMAINS:
                dom = base.primary_domain
            caps = [str(c) for c in (parsed.get("capabilities") or base.capabilities) if isinstance(c, str)]
            # Preserve multi-domain coding+browser capability if prompt combines both
            if "coding" in base.capabilities and "browser" in base.capabilities:
                for req_cap in ("coding", "terminal", "browser"):
                    if req_cap not in caps:
                        caps.append(req_cap)
                if dom in ("browser", "desktop"):
                    dom = base.primary_domain
            return IntentAnalysis(
                primary_domain=dom,
                requires_repo_inspection=base.requires_repo_inspection or dom in ("coding", "fullstack", "website"),
                requires_tests=bool(parsed.get("requires_tests", base.requires_tests)),
                requires_build=bool(parsed.get("requires_build", base.requires_build)),
                suggested_budget_profile=base.suggested_budget_profile,
                inferred_artifacts=base.inferred_artifacts,
                ambiguities=base.ambiguities,
                capabilities=caps or base.capabilities,
                intent_kind=str(parsed.get("intent_kind") or base.intent_kind),
            )
    except Exception:
        pass
    return base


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
