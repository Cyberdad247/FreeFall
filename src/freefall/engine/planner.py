"""Intent-aware, model-assisted hierarchical task planner and dynamic replanner."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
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
    return cleaned[:24] or "step"


def analyze_intent(objective: str, repo: RepoDiscovery | None = None) -> IntentAnalysis:
    """Semantic intent & environment classifier (replaces brittle single-keyword matching)."""
    low = objective.lower()
    has_coding = any(k in low for k in (
        "application", "app", "website", "portfolio", "full-stack", "fullstack", "frontend", "backend",
        "api", "database", "auth", "python", "javascript", "typescript", "bug", "fix", "refactor",
        "test", "pytest", "build", "compile", "script", "code", "repository", "repo", "server",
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
    if any(k in low for k in ("portfolio", "responsive", "website", "frontend", "html", "contact form")) and not has_browser:
        return IntentAnalysis("website", bool(repo and repo.file_count > 0), True, True, "extended_coding")
    if has_data and not any(k in low for k in ("full-stack", "portfolio", "website")):
        return IntentAnalysis("data", bool(repo and repo.file_count > 0), True, False, "medium")
    if has_coding and not has_browser:
        return IntentAnalysis(
            "coding",
            True,
            True,
            any(k in low for k in ("build", "compile", "app", "website", "full-stack")),
            "extended_coding" if any(k in low for k in ("long-running", "full-stack", "build", "create")) else "medium",
        )
    if any(k in low for k in ("file", "folder", "directory", "organize", "rename", "move", "create", "read")):
        return IntentAnalysis("filesystem", False, False, False, "medium")
    if has_browser:
        return IntentAnalysis("browser", False, False, False, "interactive")
    if has_research:
        return IntentAnalysis("research", False, False, False, "medium")
    return IntentAnalysis("desktop", False, False, False, "interactive")


class HierarchicalPlanner:
    """Decomposes natural-language objectives into validated dependency-graph SubtaskRecords."""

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

        if intent.primary_domain == "hybrid_parallel":
            return self._validate_dag(self._plan_parallel_research_and_tests(clean_obj, repo))
        if intent.primary_domain == "multi_app":
            return self._validate_dag(self._plan_multi_app_workflow(clean_obj, ctx))
        if intent.primary_domain == "website":
            return self._validate_dag(self._plan_website_from_nl(clean_obj, ctx))
        if intent.primary_domain == "fullstack":
            return self._validate_dag(self._plan_fullstack_from_nl(clean_obj, ctx))
        if intent.primary_domain == "data":
            return self._validate_dag(self._plan_data_from_nl(clean_obj, ctx, repo))
        if intent.primary_domain == "coding":
            return self._validate_dag(self._plan_coding_task(clean_obj, ctx, repo))
        if intent.primary_domain == "filesystem":
            return self._validate_dag(self._plan_filesystem_task(clean_obj, ctx))
        if intent.primary_domain == "browser":
            return self._validate_dag(self._plan_browser_task(clean_obj, ctx))
        if intent.primary_domain == "research":
            return self._validate_dag([
                SubtaskRecord(
                    id="s1", title="Gather research sources", capability=Capability.RESEARCH.value,
                    action="research_query", params={"query": clean_obj},
                    expected_outcome="Relevant facts gathered", acceptance_criteria={"non_empty": True},
                    idempotency_key="s1:research_query",
                ),
                SubtaskRecord(
                    id="s2", title="Verify findings", capability=Capability.VERIFICATION.value,
                    action="verify_summary", params={"objective": clean_obj}, depends_on=["s1"],
                    expected_outcome="Verified answer ready", acceptance_criteria={"non_empty": True},
                    idempotency_key="s2:verify_summary",
                ),
            ])
        return self._validate_dag([
            SubtaskRecord(
                id="s1", title=f"Execute desktop task: {_slug(clean_obj)}", capability=Capability.DESKTOP.value,
                action="desktop_execute", params={"objective": clean_obj},
                expected_outcome="Desktop task executed", acceptance_criteria={"non_empty": True},
                idempotent=False, idempotency_key=f"s1:desktop:{_slug(clean_obj)}",
            ),
            SubtaskRecord(
                id="s2", title="Verify desktop state", capability=Capability.VERIFICATION.value,
                action="desktop_verify", params={"objective": clean_obj}, depends_on=["s1"],
                expected_outcome="Desktop state matches objective", acceptance_criteria={"non_empty": True},
                idempotency_key="s2:desktop_verify",
            ),
        ])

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

    def _plan_website_from_nl(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        html = (
            "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n"
            "<title>Portfolio</title>\n<link rel=\"stylesheet\" href=\"styles.css\">\n</head>\n<body>\n"
            "<header><nav><a href=\"index.html\">Home</a> <a href=\"projects.html\">Projects</a> <a href=\"#contact\">Contact</a></nav></header>\n"
            "<main><section class=\"hero fade-in\"><h1>Portfolio</h1><p>Responsive multi-page site.</p></section>\n"
            "<section id=\"contact\"><form id=\"contactForm\"><input name=\"name\" required><input name=\"email\" type=\"email\" required>"
            "<textarea name=\"message\" required></textarea><button type=\"submit\">Send</button></form></section></main>\n"
            "<script src=\"app.js\"></script>\n</body>\n</html>\n"
        )
        projects_html = (
            "<!DOCTYPE html>\n<html lang=\"en\">\n<head><meta charset=\"utf-8\"><title>Projects</title>"
            "<link rel=\"stylesheet\" href=\"styles.css\"></head><body><nav><a href=\"index.html\">Home</a></nav>"
            "<h1>Projects</h1></body></html>\n"
        )
        css = (
            ":root{--bg:#f8fafc;--fg:#0f172a}body{font-family:system-ui,sans-serif;margin:0;background:var(--bg);color:var(--fg)}"
            ".fade-in{animation:fadeIn .4s ease}@keyframes fadeIn{from{opacity:0}to{opacity:1}}"
            "@media(max-width:768px){main{padding:16px}}\n"
        )
        js = "document.getElementById('contactForm')?.addEventListener('submit',(e)=>{e.preventDefault();});\n"
        test_py = (
            "from pathlib import Path\n"
            "def test_portfolio_files():\n"
            "    for f in ('index.html','projects.html','styles.css','app.js'):\n"
            "        assert Path(f).exists() and Path(f).stat().st_size > 0\n"
            "    assert '<form' in Path('index.html').read_text(encoding='utf-8')\n"
        )
        return [
            SubtaskRecord("s1", "Create index.html", Capability.CODING.value, "write_file", {"path": "index.html", "content": html}, [], "index.html created", {"file_exists": "index.html", "non_empty_file": "index.html"}),
            SubtaskRecord("s2", "Create projects.html", Capability.CODING.value, "write_file", {"path": "projects.html", "content": projects_html}, [], "projects.html created", {"file_exists": "projects.html"}),
            SubtaskRecord("s3", "Create styles.css", Capability.CODING.value, "write_file", {"path": "styles.css", "content": css}, [], "styles.css created", {"file_exists": "styles.css"}),
            SubtaskRecord("s4", "Create app.js", Capability.CODING.value, "write_file", {"path": "app.js", "content": js}, [], "app.js created", {"file_exists": "app.js"}),
            SubtaskRecord("s5", "Create verification tests", Capability.CODING.value, "write_file", {"path": "test_site.py", "content": test_py}, ["s1", "s2", "s3", "s4"], "test_site.py created", {"file_exists": "test_site.py"}),
            SubtaskRecord("s6", "Run site build check", Capability.TERMINAL.value, "run_build", {}, ["s5"], "Build checks pass", {"exit_code": 0}),
            SubtaskRecord("s7", "Run verification test suite", Capability.TERMINAL.value, "run_tests", {}, ["s6"], "All tests pass", {"exit_code": 0}),
        ]

    def _plan_fullstack_from_nl(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        backend_py = (
            "import hashlib, sqlite3\nfrom pathlib import Path\n\n"
            "class TaskApp:\n"
            "    def __init__(self, db_path: str = 'tasks.db'):\n"
            "        self.conn = sqlite3.connect(db_path)\n"
            "        self.conn.execute('CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, pw_hash TEXT)')\n"
            "        self.conn.execute('CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT, title TEXT, done INTEGER DEFAULT 0)')\n"
            "        self.conn.commit()\n"
            "    def register(self, user: str, pw: str) -> None:\n"
            "        h = hashlib.sha256(pw.encode()).hexdigest()\n"
            "        self.conn.execute('INSERT INTO users VALUES (?, ?)', (user, h)); self.conn.commit()\n"
            "    def login(self, user: str, pw: str) -> bool:\n"
            "        h = hashlib.sha256(pw.encode()).hexdigest()\n"
            "        row = self.conn.execute('SELECT pw_hash FROM users WHERE username=?', (user,)).fetchone()\n"
            "        return bool(row and row[0] == h)\n"
            "    def add_task(self, owner: str, title: str) -> int:\n"
            "        cur = self.conn.execute('INSERT INTO tasks(owner,title) VALUES (?,?)', (owner, title)); self.conn.commit(); return int(cur.lastrowid)\n"
            "    def list_tasks(self, owner: str) -> list[tuple]:\n"
            "        return self.conn.execute('SELECT id, title, done FROM tasks WHERE owner=?', (owner,)).fetchall()\n"
        )
        frontend_html = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Task Manager</title></head><body><h1>Task Manager</h1><div id='app'></div></body></html>\n"
        )
        test_py = (
            "from server import TaskApp\n"
            "def test_auth_and_persistence(tmp_path):\n"
            "    app = TaskApp(str(tmp_path / 't.db'))\n"
            "    app.register('alice', 's3cr3t')\n"
            "    assert app.login('alice', 's3cr3t') is True\n"
            "    assert app.login('alice', 'wrong') is False\n"
            "    tid = app.add_task('alice', 'Ship v2')\n"
            "    assert any(r[0] == tid and r[1] == 'Ship v2' for r in app.list_tasks('alice'))\n"
        )
        return [
            SubtaskRecord("s1", "Implement backend auth & DB persistence", Capability.CODING.value, "write_file", {"path": "server.py", "content": backend_py}, [], "server.py created", {"file_exists": "server.py"}),
            SubtaskRecord("s2", "Create responsive frontend", Capability.CODING.value, "write_file", {"path": "index.html", "content": frontend_html}, [], "index.html created", {"file_exists": "index.html"}),
            SubtaskRecord("s3", "Create integration tests", Capability.CODING.value, "write_file", {"path": "test_app.py", "content": test_py}, ["s1", "s2"], "test_app.py created", {"file_exists": "test_app.py"}),
            SubtaskRecord("s4", "Validate build", Capability.TERMINAL.value, "run_build", {}, ["s3"], "Build succeeds", {"exit_code": 0}),
            SubtaskRecord("s5", "Run full-stack tests", Capability.TERMINAL.value, "run_tests", {}, ["s4"], "All tests pass", {"exit_code": 0}),
        ]

    def _plan_data_from_nl(self, objective: str, ctx: dict[str, Any], repo: RepoDiscovery | None) -> list[SubtaskRecord]:
        target_csv = ctx.get("csv_path") or "data.csv"
        script = (
            "import csv, json, sys\nfrom pathlib import Path\n\n"
            "def analyze(csv_path: str, report_path: str = 'report.md') -> dict:\n"
            "    rows = list(csv.DictReader(Path(csv_path).read_text(encoding='utf-8').splitlines()))\n"
            "    summary = {'row_count': len(rows), 'columns': list(rows[0].keys()) if rows else []}\n"
            "    lines = ['# Data Analysis Report', f'- Rows: {summary[\"row_count\"]}', f'- Columns: {\", \".join(summary[\"columns\"])}']\n"
            "    Path(report_path).write_text('\\n'.join(lines) + '\\n', encoding='utf-8')\n"
            "    return summary\n\n"
            f"if __name__ == '__main__':\n    print(json.dumps(analyze(sys.argv[1] if len(sys.argv) > 1 else '{target_csv}')))\n"
        )
        steps = [
            SubtaskRecord("s1", "Inspect workspace for CSV/data files", Capability.CODING.value, "index_codebase", {}, [], "Workspace indexed", {"non_empty": True}),
            SubtaskRecord("s2", "Write CSV analyzer script", Capability.CODING.value, "write_file", {"path": "analyze_csv.py", "content": script}, ["s1"], "analyze_csv.py created", {"file_exists": "analyze_csv.py"}),
        ]
        if ctx.get("csv_content") is not None:
            steps.append(SubtaskRecord("s2b", f"Create {target_csv}", Capability.DATA.value, "write_file", {"path": target_csv, "content": ctx["csv_content"]}, ["s1"], "CSV written", {"file_exists": target_csv, "valid_csv": True}))
            run_deps = ["s2", "s2b"]
        else:
            run_deps = ["s2"]
        steps.append(SubtaskRecord("s3", "Run data analysis & generate report", Capability.TERMINAL.value, "run_terminal", {"command": f'python -c "import analyze_csv; analyze_csv.analyze(\'{target_csv}\')"' if False else ""}, run_deps))
        # Use sys.executable safely via python_eval or run_tests
        test_py = (
            "from pathlib import Path\nimport analyze_csv\n"
            f"def test_analyze(tmp_path):\n"
            f"    p = Path('{target_csv}')\n"
            f"    if not p.exists():\n"
            f"        p = tmp_path / 'sample.csv'\n"
            f"        p.write_text('name,value\\na,10\\nb,20\\n', encoding='utf-8')\n"
            f"    out = tmp_path / 'rep.md'\n"
            f"    res = analyze_csv.analyze(str(p), str(out))\n"
            f"    assert res['row_count'] >= 1 and out.exists()\n"
        )
        steps[-1] = SubtaskRecord("s3", "Write data analysis verification test", Capability.CODING.value, "write_file", {"path": "test_analyze_csv.py", "content": test_py}, run_deps, "Test written", {"file_exists": "test_analyze_csv.py"})
        steps.append(SubtaskRecord("s4", "Run data analysis tests", Capability.TERMINAL.value, "run_tests", {}, ["s3"], "Analysis verified", {"exit_code": 0}))
        return steps

    def _plan_parallel_research_and_tests(self, objective: str, repo: RepoDiscovery | None) -> list[SubtaskRecord]:
        return [
            SubtaskRecord("s1", "Research project documentation", Capability.RESEARCH.value, "research_query", {"query": objective}, [], "Docs gathered", {"non_empty": True}),
            SubtaskRecord("s2", "Run existing test suite", Capability.TERMINAL.value, "run_tests", {}, [], "Tests executed", {"exit_code": 0}),
            SubtaskRecord("s3", "Verify combined outcomes", Capability.VERIFICATION.value, "verify_summary", {"objective": objective}, ["s1", "s2"], "Both branches verified", {"non_empty": True}),
        ]

    def _plan_multi_app_workflow(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        return [
            SubtaskRecord("s1", "Execute browser step", Capability.BROWSER.value, "browser_execute", {"objective": objective, "url": ctx.get("url", "")}, [], "Browser step complete", {"non_empty": True}, idempotent=False),
            SubtaskRecord("s2", "Execute desktop editor step", Capability.DESKTOP.value, "desktop_execute", {"objective": objective}, ["s1"], "Desktop step complete", {"non_empty": True}, idempotent=False),
            SubtaskRecord("s3", "Verify filesystem output", Capability.FILESYSTEM.value, "index_codebase", {}, ["s2"], "Workspace verified", {"non_empty": True}),
        ]

    def _plan_coding_task(self, objective: str, ctx: dict[str, Any], repo: RepoDiscovery | None) -> list[SubtaskRecord]:
        target_file = ctx.get("target_file")
        test_cmd = ctx.get("test_cmd")
        steps: list[SubtaskRecord] = [
            SubtaskRecord("s1", "Discover repository architecture", Capability.CODING.value, "index_codebase", {}, [], "Repository files indexed", {"non_empty": True}, idempotency_key="s1:index_codebase")
        ]
        prev = "s1"
        if target_file and ctx.get("content") is not None:
            steps.append(SubtaskRecord("s2", f"Write {target_file}", Capability.CODING.value, "write_file", {"path": target_file, "content": ctx["content"]}, [prev], f"{target_file} written", {"file_exists": target_file}, idempotency_key=f"s2:write:{target_file}"))
            prev = "s2"
            if str(target_file).endswith(".py"):
                steps.append(SubtaskRecord("s3", f"Validate syntax for {target_file}", Capability.CODING.value, "validate_syntax", {"path": target_file}, [prev], "Syntax valid", {"exit_code": 0}, idempotency_key=f"s3:syntax:{target_file}"))
                prev = "s3"
        elif target_file and ctx.get("target") is not None and ctx.get("replacement") is not None:
            steps.append(SubtaskRecord("s2", f"Edit {target_file}", Capability.CODING.value, "edit_file", {"path": target_file, "target": ctx["target"], "replacement": ctx["replacement"]}, [prev], f"{target_file} updated", {"file_exists": target_file}, idempotent=False, idempotency_key=f"s2:edit:{target_file}"))
            prev = "s2"
        elif repo is None or repo.file_count == 0:
            # Empty workspace without explicit filenames: scaffold a working Python module + test
            steps.append(SubtaskRecord("s2", "Implement application module", Capability.CODING.value, "write_file", {"path": "app.py", "content": "def run_app() -> dict:\n    return {'status': 'ok'}\n"}, [prev], "app.py created", {"file_exists": "app.py"}))
            steps.append(SubtaskRecord("s3", "Create unit tests", Capability.CODING.value, "write_file", {"path": "test_app.py", "content": "from app import run_app\ndef test_run_app():\n    assert run_app()['status'] == 'ok'\n"}, ["s2"], "test_app.py created", {"file_exists": "test_app.py"}))
            prev = "s3"

        if test_cmd or (repo and repo.test_commands) or any(k in objective.lower() for k in ("test", "build", "debug", "fix", "create", "application")):
            steps.append(SubtaskRecord(f"s{len(steps) + 1}", "Run tests and verify build", Capability.TERMINAL.value, "run_tests", {"test_cmd": test_cmd} if test_cmd else {}, [prev], "All tests pass", {"exit_code": 0}, idempotency_key=f"s{len(steps) + 1}:run_tests"))
        return steps

    def _plan_filesystem_task(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        target_file = ctx.get("target_file")
        if target_file and ctx.get("content") is not None:
            return [
                SubtaskRecord("s1", f"Write file {target_file}", Capability.FILESYSTEM.value, "write_file", {"path": target_file, "content": ctx["content"]}, [], "File created", {"file_exists": target_file}, idempotency_key=f"s1:write:{target_file}"),
                SubtaskRecord("s2", f"Read back {target_file}", Capability.FILESYSTEM.value, "read_file", {"path": target_file}, ["s1"], "File readable", {"non_empty": True}, idempotency_key=f"s2:read:{target_file}"),
            ]
        return [SubtaskRecord("s1", "Inspect workspace files", Capability.FILESYSTEM.value, "index_codebase", {}, [], "Files listed", {"non_empty": True}, idempotency_key="s1:index_codebase")]

    def _plan_browser_task(self, objective: str, ctx: dict[str, Any]) -> list[SubtaskRecord]:
        return [
            SubtaskRecord("s1", "Execute browser workflow", Capability.BROWSER.value, "browser_execute", {"objective": objective, "url": ctx.get("url", "")}, [], "Browser workflow completed", {"non_empty": True}, idempotent=False, idempotency_key=f"s1:browser:{_slug(objective)}"),
            SubtaskRecord("s2", "Verify browser state", Capability.VERIFICATION.value, "browser_verify", {"objective": objective}, ["s1"], "Browser state verified", {"non_empty": True}, idempotency_key="s2:browser_verify"),
        ]

    def replan_on_failure(
        self,
        state: TaskState,
        failed_subtask: SubtaskRecord,
        failure_class: FailureClass,
        error_msg: str,
        decision: RecoveryDecision | None = None,
    ) -> list[SubtaskRecord]:
        """Dynamically insert concrete corrective subtasks based on failure diagnosis."""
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
