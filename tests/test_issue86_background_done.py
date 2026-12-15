"""Issue #86: Background mode never plans global shortcuts, and `done` after
`open "App"` is checked against the frontmost app."""
import asyncio

from freefall.brain import prompt
from freefall.brain.loop import global_shortcut, same_app
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider

from test_brain import make


def keys_down(backend):
    return [e.key for e in backend.posted if e.kind == "key_down"]


def test_prompt_launches_apps_with_open_not_spotlight():
    text = prompt._MAC_PROMPT
    assert 'open "App Name"' in text
    assert "cmd+space opens Spotlight" not in text and "cmd+tab switches apps" not in text


def test_background_context_names_the_mode():
    brain, provider, *_ = make(['done "ok"\n'], background=True)
    brain.cfg.dry_run = False
    asyncio.run(brain.run("open Google Chrome"))
    ctx = provider.calls[0]["messages"][1].content
    assert "Mode: background" in ctx and 'open "App Name"' in ctx


def test_global_shortcuts_are_recognised():
    assert global_shortcut(parse_line("press cmd+space", width=100, height=100))
    assert global_shortcut(parse_line("press cmd+tab", width=100, height=100))
    assert not global_shortcut(parse_line("press cmd+l", width=100, height=100))
    assert not global_shortcut(parse_line("press space", width=100, height=100))


def test_background_refuses_spotlight_and_skips_the_rest_of_the_turn():
    scripts = ['press cmd+space\ntype "Google Chrome"\npress return\ndone "Opened Google Chrome."\n',
               'open "Google Chrome"\ndone "Opened Google Chrome."\n']
    brain, provider, backend, _ = make(scripts, background=True, app_response_timeout_s=0.05, early_done_threshold=None)
    brain.cfg.dry_run = False
    brain.frontmost_app = lambda: "Google Chrome"
    result = asyncio.run(brain.run("Can you open up Google Chrome?"))
    # Nothing from the Spotlight turn reached the app, and its done was not taken.
    assert backend.posted == []
    assert result.status == "done" and result.turns == 2
    ctx2 = provider.calls[1]["messages"][1].content
    assert "refused: in Background mode" in ctx2 and 'open "App Name"' in ctx2
    assert "(skipped: an earlier line was refused)" in ctx2


def test_spotlight_still_runs_outside_background_mode():
    brain, provider, backend, _ = make(['press cmd+space\ndone "ok"\n'])
    asyncio.run(brain.run("t"))
    assert "space" in keys_down(backend)


def test_same_app_matching():
    assert same_app("Google Chrome", "Google Chrome")
    assert same_app("Chrome", "Google Chrome")
    assert same_app("Downloads", "Finder")  # a folder opens in Finder
    assert not same_app("Google Chrome", "Safari")


def test_done_after_open_is_refused_while_another_app_is_in_front():
    scripts = ['open "Google Chrome"\ndone "Opened Google Chrome."\n',
               'open "Google Chrome"\ndone "Opened Google Chrome."\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.95})  # the pixel judge alone would pass it
    brain, provider, backend, _ = make(scripts, decider=decider, max_turns=2, app_response_timeout_s=0.05,
                                       early_done_threshold=None)
    brain.cfg.dry_run = False
    brain.frontmost_app = lambda: "Safari"
    result = asyncio.run(brain.run("open Google Chrome"))
    assert result.status == "unverified" and result.verified_p == 0.0
    ctx2 = provider.calls[1]["messages"][1].content
    assert '"Google Chrome" is not in front (the frontmost app is "Safari")' in ctx2


def test_done_after_open_passes_when_the_app_is_in_front():
    brain, provider, backend, _ = make(['open "Chrome"\ndone "Opened Chrome."\n'], app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    brain.frontmost_app = lambda: "Google Chrome"
    result = asyncio.run(brain.run("open Chrome"))
    assert result.status == "done" and result.turns == 1


def test_done_check_is_skipped_when_the_front_app_is_unknown_or_dry_run():
    for dry, front in ((False, None), (True, "Safari")):
        brain, provider, backend, _ = make(['open "Google Chrome"\ndone "ok"\n'], app_response_timeout_s=0.05)
        brain.cfg.dry_run = dry
        brain.frontmost_app = lambda front=front: front
        result = asyncio.run(brain.run("open Google Chrome"))
        assert result.status == "done"


def test_session_brain_knows_background_mode_and_the_reported_front_app():
    from freefall.config import Config
    from freefall.server.session import Session

    s = Session(Config(provider="fake:demo", decider="fake"))
    try:
        s.mode = "background"
        b = s.brain()
        assert b.cfg.background and b.frontmost_app() is None
        s.state["frontmost_app"] = "Google Chrome"
        assert b.frontmost_app() == "Google Chrome"
        s.mode = "drive"
        assert not s.brain().cfg.background
    finally:
        s.tasks.close()
