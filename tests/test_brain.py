import asyncio

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig, timing_table
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def make(script, decider=None, delay=0.0, **cfg):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5, delay_s=delay)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(**{"max_turns": 3, **cfg}),
        printer=lambda msg: None,
    )
    return brain, provider, backend, decider


def test_commands_dispatch_while_model_is_still_streaming():
    script = "click 10 10\n" + "x" * 200 + "\ndone \"ok\"\n"
    brain, provider, backend, _ = make(script, delay=0.005)
    result = asyncio.run(brain.run("test"))
    assert result.status == "done"
    first = result.timings[0]
    # The click was dispatched long before the provider finished streaming.
    assert first.dispatched_t is not None
    assert provider.timing.done_at is not None
    assert brain.clock.from_mono(provider.timing.done_at) - first.dispatched_t > 0.1
    assert [e.kind for e in backend.posted][:3] == ["mouse_move", "mouse_down", "mouse_up"]


def test_context_carries_held_modifiers_and_confirmed_commands():
    scripts = ["hold shift\nclick 5 5\n", 'release shift\ndone "ok"\n']
    brain, provider, backend, _ = make(scripts)
    result = asyncio.run(brain.run("select things"))
    assert result.status == "done" and result.turns == 2
    second_ctx = provider.calls[1]["messages"][1].content
    assert "Held modifiers: shift" in second_ctx
    assert "click 5 5 (ok, simulated, would ask user)" in second_ctx
    assert "Mode: dry-run" in second_ctx
    assert brain.executor.held.describe() == "none"


def test_rejected_lines_feed_back_and_risky_commands_are_flagged():
    scripts = ["click 99999 1\n", 'type "pay now"\ndone "x"\n']
    decider = FakeDecider({"risk": 4})
    brain, provider, backend, _ = make(scripts, decider=decider)
    result = asyncio.run(brain.run("t"))
    ctx2 = provider.calls[1]["messages"][1].content
    assert "rejected 'click 99999 1'" in ctx2
    typed = [t for t in result.timings if t.command.startswith("type")][0]
    assert typed.extra["verdict"] == "confirm" and typed.extra["risk"] == 1.0
    assert "risk" in decider.calls[0]["questions"]


def test_live_mode_denies_unconfirmed_risky_action():
    brain, provider, backend, _ = make(['type "delete everything"\ndone "x"\n'], decider=FakeDecider({"risk": 4}))
    brain.cfg.dry_run = False
    brain.gate.live = True  # no confirm callback -> deny
    result = asyncio.run(brain.run("t"))
    assert backend.posted == []
    assert result.timings[0].extra["verdict"] == "deny"


def test_kill_switch_stops_run():
    brain, provider, backend, _ = make(["click 1 1\n" * 50], delay=0.01)

    async def go():
        async def kill():
            await asyncio.sleep(0.05)
            brain.killswitch.trigger("test")

        asyncio.create_task(kill())
        return await brain.run("t")

    result = asyncio.run(go())
    assert result.status == "stopped"
    assert len(result.timings) < 50


def test_step_done_verification_and_timing_table():
    brain, provider, backend, decider = make(['done "finished"\n'])
    result = asyncio.run(brain.run("t"))
    assert result.summary == "finished"
    assert any("step_done" in c["questions"] for c in decider.calls)
    table = timing_table(result.timings)
    assert "obs" in table and "done" in table


def test_no_commands_produces_feedback():
    brain, provider, backend, _ = make(["I think I should click.\n", 'done "ok"\n'])
    asyncio.run(brain.run("t"))
    assert "no valid command lines" in provider.calls[1]["messages"][1].content


def test_note_and_task_commands_update_store():
    brain, provider, backend, _ = make(['note "the button is blue"\ntask add "second job"\ndone "ok"\n'])
    asyncio.run(brain.run("first job"))
    titles = [t.title for t in brain.tasks.list()]
    assert titles == ["first job", "second job"]
    assert brain.tasks.notes() == ["the button is blue"]


def test_done_with_low_step_done_is_unverified_in_dry_run():
    brain, provider, backend, _ = make(['done "searched"\n'], decider=FakeDecider({"risk": 0, "step_done": 0.0}))
    result = asyncio.run(brain.run("t"))
    assert result.status == "unverified" and result.verified_p == 0.0
    assert "step_done p=0.00" in result.error and "dry-run" in result.error
    assert len(provider.calls) == 1


def test_done_with_low_step_done_keeps_going_in_live_mode():
    scripts = ['done "too early"\n', 'done "really done"\n']
    brain, provider, backend, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=2)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert len(provider.calls) == 2
    assert "not done yet" in provider.calls[1]["messages"][1].content
    assert result.status == "unverified" and "no turns left" in result.error
