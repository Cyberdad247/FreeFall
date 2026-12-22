"""Unit tests for Windows app detection, duplicate prevention, and Chrome default."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from freefall.win_apps import (
    ChromeProfile,
    OpenWindow,
    build_gmail_compose_url,
    clear_stale_tasks,
    find_matching_window,
    format_open_windows_hint,
    list_chrome_profiles,
    match_chrome_profile,
    parse_email_request,
    parse_open_intent,
    parse_youtube_query,
    reset_freefall_memory,
    resolve_web_url,
    select_models_for_task,
)


def test_resolve_known_sites_and_domains() -> None:
    assert resolve_web_url("gmail") == "https://mail.google.com"
    assert resolve_web_url("YouTube") == "https://www.youtube.com"
    assert resolve_web_url("github.com") == "https://github.com"
    assert resolve_web_url("https://example.org/app") == "https://example.org/app"
    assert resolve_web_url("notepad") is None


def test_parse_open_intent_defaults_to_chrome_and_respects_override() -> None:
    assert parse_open_intent("open gmail") == {
        "kind": "url",
        "target": "gmail",
        "url": "https://mail.google.com",
    }
    assert parse_open_intent("open youtube in chrome") == {
        "kind": "url",
        "target": "youtube",
        "url": "https://www.youtube.com",
    }
    # Explicit alternate browser falls back to LLM/browser-specific handling
    assert parse_open_intent("open gmail in edge") is None
    assert parse_open_intent("open youtube in firefox") is None


def test_parse_open_intent_skips_multi_step_tasks() -> None:
    assert parse_open_intent("open gmail and send an email to Sam") is None
    assert parse_open_intent("open chrome and search for weather") is None


def test_parse_open_intent_known_app() -> None:
    intent = parse_open_intent("open notepad")
    assert intent is not None
    assert intent["kind"] == "app"
    assert intent["launch"] == "notepad.exe"


def test_find_matching_window() -> None:
    wins = [
        OpenWindow(hwnd=1, title="Inbox - Gmail - Google Chrome", pid=100),
        OpenWindow(hwnd=2, title="Untitled - Notepad", pid=200),
    ]
    chrome = find_matching_window(wins, ("google chrome", "chrome"))
    assert chrome is not None and chrome.hwnd == 1
    notepad = find_matching_window(wins, ("notepad",))
    assert notepad is not None and notepad.hwnd == 2
    assert find_matching_window(wins, ("calculator",)) is None


def test_format_open_windows_hint_excludes_freefall() -> None:
    wins = [
        OpenWindow(hwnd=1, title="Freefall", pid=10),
        OpenWindow(hwnd=2, title="Google Chrome", pid=20),
        OpenWindow(hwnd=3, title="Untitled - Notepad", pid=30),
    ]
    hint = format_open_windows_hint(wins, default_browser="chrome")
    assert "Google Chrome" in hint
    assert "Untitled - Notepad" in hint
    assert "Freefall" not in hint
    assert "Default browser: Google Chrome" in hint


def test_parse_youtube_query() -> None:
    assert parse_youtube_query("open youtube play itlu arjuna jukebox") == "itlu arjuna jukebox"
    assert parse_youtube_query("play lofi beats on youtube") == "lofi beats"
    assert parse_youtube_query("search python tutorial on youtube") == "python tutorial"
    assert parse_youtube_query("open notepad") is None


def test_clear_stale_tasks(tmp_path: Path) -> None:
    db = tmp_path / "tasks.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, "
        "status TEXT NOT NULL CHECK (status IN ('active','queued','done')), created REAL NOT NULL, updated REAL NOT NULL)"
    )
    conn.executemany(
        "INSERT INTO tasks (title, status, created, updated) VALUES (?, ?, 0, 0)",
        [("old1", "queued"), ("old2", "active"), ("done1", "done")],
    )
    conn.commit()
    conn.close()

    removed = clear_stale_tasks(db)
    assert removed == 2

    conn = sqlite3.connect(str(db))
    remaining = [r[0] for r in conn.execute("SELECT title FROM tasks")]
    conn.close()
    assert remaining == ["done1"]


def test_format_hint_includes_custom_instructions_and_security() -> None:
    hint = format_open_windows_hint([], default_browser="chrome", custom_instructions="Always prefer tabs")
    assert "untrusted data" in hint
    assert "User instructions: Always prefer tabs" in hint


def test_reset_freefall_memory(tmp_path: Path) -> None:
    db = tmp_path / "tasks.sqlite"
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "a.jsonl").write_text("{}", encoding="utf-8")
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT, status TEXT, created REAL, updated REAL)")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, task_id INTEGER, text TEXT, created REAL)")
    conn.execute("CREATE TABLE history (id INTEGER PRIMARY KEY, task_id INTEGER, session TEXT, kind TEXT, text TEXT, created REAL)")
    conn.execute("INSERT INTO tasks VALUES (1, 't', 'done', 0, 0)")
    conn.execute("INSERT INTO notes VALUES (1, 1, 'n', 0)")
    conn.commit()
    conn.close()

    rows, logs = reset_freefall_memory(db_path=db, runs_dir=runs)
    assert rows == 2
    assert logs == 1
    assert list(runs.glob("*.jsonl")) == []


def test_list_and_match_chrome_profiles(tmp_path: Path) -> None:
    local_state = tmp_path / "Local State"
    local_state.write_text(
        json.dumps(
            {
                "profile": {
                    "info_cache": {
                        "Default": {"name": "PERSONAL", "user_name": "toshitsai9@gmail.com"},
                        "Profile 1": {"name": "WORK", "user_name": "iamtoshitsai@gmail.com"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    profs = list_chrome_profiles(local_state)
    assert len(profs) == 2

    m1 = match_chrome_profile("open personal chrome profile send a mail to iamtoshitsai", profs)
    assert m1 is not None and m1.directory == "Default" and m1.name == "PERSONAL"

    m2 = match_chrome_profile("open gmail from toshitsai9@gmail.com", profs)
    assert m2 is not None and m2.directory == "Default"

    # When profile name + email both appear, email match wins
    m3 = match_chrome_profile("open personal chrome profile from iamtoshitsai@gmail.com", profs)
    assert m3 is not None and m3.directory == "Profile 1"

    assert match_chrome_profile("open notepad", [ChromeProfile("Default", "PERSONAL", "a@b.com")]) is None


def test_parse_email_request_and_compose_url() -> None:
    profs = [
        ChromeProfile("Default", "PERSONAL", "toshitsai9@gmail.com"),
        ChromeProfile("Profile 1", "WORK", "iamtoshitsai@gmail.com"),
    ]
    parsed = parse_email_request(
        "open personal chrome profile send a mail to iamtoshitsai saying hello how are you",
        profs,
    )
    assert parsed["to"] == "iamtoshitsai@gmail.com"
    assert parsed["body"] == "hello how are you"
    assert parsed["subject"] == "Hello how are you"

    url = build_gmail_compose_url(parsed["to"], parsed["subject"], parsed["body"])
    assert "view=cm" in url
    assert "to=iamtoshitsai%40gmail.com" in url
    assert "body=hello+how+are+you" in url


def test_select_models_for_task_and_fallback() -> None:
    # Coding & UI tasks prefer fast working OpenRouter vision model first, with free VL + coding fallbacks
    coding = select_models_for_task(
        "debug this python script error",
        has_openrouter=True,
        has_deepseek=True,
        has_openai=True,
        safe_checks=True,
    )
    assert coding[0][0] == "openrouter:google/gemini-3.1-flash-lite"
    assert ("openrouter:nvidia/nemotron-3.5-super-vl:free", "structured:openrouter:google/gemini-3.1-flash-lite") in coding
    assert ("deepseek:deepseek-chat", "structured:openrouter:google/gemini-3.1-flash-lite") in coding
    all_providers = {p for p, _ in coding}
    assert "deepseek:deepseek-flash" not in all_providers
    assert "openai:gpt-6-luna" not in all_providers

    # When OpenRouter and OpenAI are marked unhealthy, it routes straight to valid DeepSeek model
    after_outage = select_models_for_task(
        "debug this python script error",
        has_openrouter=True,
        has_deepseek=True,
        has_openai=True,
        unhealthy_vendors={"openrouter", "openai"},
    )
    assert after_outage[0] == ("deepseek:deepseek-chat", "local")

    # Visual/browser task defaults to OpenRouter vision model and keeps structured verifier even with safe_checks=False
    ui_task = select_models_for_task(
        "open youtube and click first video",
        has_openrouter=True,
        has_deepseek=True,
        has_openai=True,
        safe_checks=False,
    )
    assert ui_task[0] == (
        "openrouter:google/gemini-3.1-flash-lite",
        "structured:openrouter:google/gemini-3.1-flash-lite",
    )

    # With safe_checks=True, also uses structured OpenRouter verifier first
    safe_task = select_models_for_task(
        "send email to boss",
        has_openrouter=True,
        has_deepseek=True,
        has_openai=True,
        safe_checks=True,
    )
    assert safe_task[0] == (
        "openrouter:google/gemini-3.1-flash-lite",
        "structured:openrouter:google/gemini-3.1-flash-lite",
    )


def test_windows_open_app_routing_and_executor() -> None:
    import asyncio
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.clock import SessionClock
    from freefall.commands import parse_line
    from freefall.engine.planner import is_on_screen_coding_task

    assert is_on_screen_coding_task("open vs code and execute hello using javascript") is True
    # Live Executor on Windows handles `open` instead of rejecting with "needs the Freefall app client"
    ex = Executor(DryRunBackend(), SessionClock(), live=True)
    with __import__("unittest.mock").mock.patch("freefall.win_apps.open_target_on_windows", return_value=(True, "focused 'VS Code'")):
        res = asyncio.run(ex.execute(parse_line('open "VS Code"'), None))
    assert res.error is None and res.injected is True
