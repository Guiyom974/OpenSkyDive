"""Tests for CR55: carry-on step limit, CAPTCHA/2FA handoff, [NEW] diffs, false-done guard, and bounded resume."""

from __future__ import annotations

import itertools
import threading
import time
from types import SimpleNamespace
from typing import Any

from conftest import element, snapshot, window
from openskydive import desktop, pages
from openskydive.agent import MAX_CARRY_ON, MAX_STEPS, Agent, Result, Step
from openskydive.config import Config
from openskydive.desktop import EffectStatus, Outcome, Question
from openskydive.inbox import Pause, TaskControl
from openskydive.limits import Constraints
from openskydive.policy import Policy
from openskydive.session import RESUME_TTL_S, ResumeNote, Session, wants_resume
from openskydive.tools import Call


class _ScriptedPlanner:
    """Returns scripted calls one after another, repeating the last one."""

    def __init__(self, *calls: Call) -> None:
        self._calls = itertools.chain(calls, itertools.repeat(calls[-1]))
        self.situations: list[Any] = []

    def next_action(self, situation: Any, check: Any = None) -> Call:
        self.situations.append(situation)
        return next(self._calls)

    def answer(self, question: str) -> str:
        return f"answer: {question}"


class _Watch:
    def check_running(self) -> None:
        return None

    def wait_idle(self, quiet: float = 0.0, on_wait: Any = None) -> float:
        return 0.0


class _ProgressHands:
    """Hands whose screen changes every step, with optional carry-on approval callback."""

    def __init__(
        self,
        *outcomes: Outcome,
        carry_on_replies: tuple[bool, ...] = (),
        snapshots: list[Any] | None = None,
    ) -> None:
        self._outcomes = itertools.chain(
            outcomes or (Outcome("ok", "changed", effect=EffectStatus.OBSERVED),),
            itertools.repeat(Outcome("ok", "changed", effect=EffectStatus.OBSERVED)),
        )
        self._carry_replies = list(carry_on_replies)
        self._snapshots = list(snapshots) if snapshots is not None else None
        self.carry_asks: list[tuple[int, int]] = []
        self.performed: list[Call] = []
        self.highlighted: list[Any] = []
        self.looks = 0

    def observe(self, _goal: str) -> Any:
        idx = self.looks
        self.looks += 1
        if self._snapshots is not None:
            return self._snapshots[min(idx, len(self._snapshots) - 1)]
        return snapshot(element(id=1, name="Next"), element(id=2, name="Apply"), element("Text", f"Step {idx}", id=3))

    def is_app(self, _name: str) -> bool:
        return False

    def perform(self, call: Call, _seen: Any, _goal: str) -> Outcome:
        self.performed.append(call)
        return next(self._outcomes)

    def ask_carry_on(self, steps_taken: int, extra_steps: int = 20) -> bool:
        self.carry_asks.append((steps_taken, extra_steps))
        return self._carry_replies.pop(0) if self._carry_replies else False

    def highlight_rect(self, rect: Any) -> None:
        self.highlighted.append(rect)


def test_carry_on_at_step_limit_extends_to_60_and_respects_origin() -> None:
    """CR55: Approving carry-on extends by +20 up to 60 steps; declining stops at 20; remote/MCP never ask."""
    # Approve twice -> reaches hard ceiling of 60 steps (MAX_STEPS * (1 + MAX_CARRY_ON)).
    hands = _ProgressHands(carry_on_replies=(True, True, True))
    calls = [Call("click", {"element": 1 + i % 2, "kind": "left"}) for i in range(70)]
    res = Agent(_ScriptedPlanner(*calls), hands, _Watch()).run("process all rows")
    assert res.end == "fail"
    assert len(res.steps) == MAX_STEPS * (1 + MAX_CARRY_ON)
    assert hands.carry_asks == [(20, 20), (40, 20)]

    # Declining carry-on stops cleanly at step 20.
    hands_no = _ProgressHands(carry_on_replies=(False,))
    res_no = Agent(_ScriptedPlanner(*calls), hands_no, _Watch()).run("process all rows")
    assert res_no.end == "fail"
    assert len(res_no.steps) == MAX_STEPS
    assert hands_no.carry_asks == [(20, 20)]

    # Desktop.ask_carry_on asks strictly (non-waivable) for local owner, and refuses MCP/remote origins.
    asked: list[Question] = []

    class FakeUi:
        def confirm(self, q: Question) -> bool:
            asked.append(q)
            return True

    local_desk = desktop.Desktop(
        SimpleNamespace(),
        SimpleNamespace(),
        Policy("do work"),
        FakeUi(),
        [],  # type: ignore[arg-type]
    )
    assert local_desk.ask_carry_on(20, 20) is True
    assert len(asked) == 1 and asked[0].strict is True and "20" in asked[0].text

    remote_desk = desktop.Desktop(
        SimpleNamespace(),
        SimpleNamespace(),
        Policy("do work", origin="remote:phone1"),
        FakeUi(),  # type: ignore[arg-type]
        [],
    )
    assert remote_desk.ask_carry_on(20, 20) is False
    assert len(asked) == 1  # never asked remote origin


def test_captcha_and_2fa_human_handoff_pauses_and_never_clicks() -> None:
    """CR55: CAPTCHA/2FA challenges pause for human completion and never receive automated clicks."""
    captcha_el = element("CheckBox", "I'm not a robot", id=1)
    captcha_snap = snapshot(captcha_el, active=window("Verify you are human - Chrome", "chrome.exe"))
    clean_snap = snapshot(element("Button", "Continue", id=1), active=window("Dashboard - Chrome", "chrome.exe"))

    challenge = pages.needs_human_handoff(captcha_snap)
    assert challenge is not None and challenge.kind == "captcha"
    assert pages.is_captcha_control(captcha_el) is True

    # French CAPTCHA and 2FA detection.
    fr_captcha = snapshot(
        element("CheckBox", "Je ne suis pas un robot", id=1), active=window("Vérification", "chrome.exe")
    )
    assert pages.needs_human_handoff(fr_captcha) is not None
    twofa_snap = snapshot(
        element("Text", "Enter the 6-digit verification code from your authenticator app", id=1),
        active=window("Account Login", "chrome.exe"),
    )
    twofa = pages.needs_human_handoff(twofa_snap)
    assert twofa is not None and twofa.kind == "2fa"

    # Long Document text mentioning CAPTCHA must NOT false-trigger.
    doc_snap = snapshot(
        element("Document", "Article explaining how reCAPTCHA and Cloudflare Turnstile work on the web " * 3, id=1),
        active=window("Tech Blog - Chrome", "chrome.exe"),
    )
    assert pages.needs_human_handoff(doc_snap) is None

    # Agent without TaskControl stops cleanly with "ask" and zero clicks performed.
    hands_ask = _ProgressHands(snapshots=[captcha_snap])
    res_ask = Agent(_ScriptedPlanner(Call("click", {"element": 1, "kind": "left"})), hands_ask, _Watch()).run(
        "submit form"
    )
    assert res_ask.end == "ask"
    assert "human verification" in res_ask.message.casefold()
    assert hands_ask.performed == []

    # Agent with TaskControl pauses, calls on_pause, resumes when owner continues, and re-observes clean screen.
    control = TaskControl()
    pauses: list[Pause] = []

    def on_pause(pause: Pause) -> None:
        pauses.append(pause)
        threading.Thread(target=lambda: (time.sleep(0.02), control.resume(pause)), daemon=True).start()

    hands_pause = _ProgressHands(snapshots=[captcha_snap, clean_snap])
    res_pause = Agent(
        _ScriptedPlanner(Call("done", {"message": "Submitted."})),
        hands_pause,
        _Watch(),
        control=control,
        on_pause=on_pause,
    ).run("submit form")
    assert len(pauses) == 1
    assert "human verification" in pauses[0].reason.casefold()
    assert res_pause.end == "done"
    assert hands_pause.performed == []


def test_new_controls_tagged_and_new_popups_promoted() -> None:
    """CR55: Newly appeared controls are tagged [NEW] and newly appeared popup items move to the top."""
    snap1 = snapshot(element("Button", "File", id=1), element("Button", "Edit", id=2))
    snap2 = snapshot(
        element("Button", "File", id=1),
        element("Button", "Edit", id=2),
        element("Button", "Export PDF", id=3),
    )
    snap3 = snapshot(
        element("Button", "File", id=1),
        element("Button", "Export PDF", id=3),
        element("MenuItem", "Save As...", id=4, in_popup=True),
        element("MenuItem", "Print...", id=5, in_popup=True),
    )
    hands = _ProgressHands(snapshots=[snap1, snap2, snap3])
    planner = _ScriptedPlanner(
        Call("click", {"element": 1, "kind": "left"}),
        Call("click", {"element": 3, "kind": "left"}),
        Call("done", {"message": "Done."}),
    )
    res = Agent(planner, hands, _Watch()).run("export as PDF")
    assert res.end == "done"
    # Step 1 has no prior snapshot -> zero [NEW] tags.
    assert all("[NEW]" not in line for line in planner.situations[0].elements)
    # Step 2 tags newly appeared Export PDF with [NEW] while File/Edit remain untagged.
    step2_elems = planner.situations[1].elements
    assert any("Export PDF" in line and "[NEW]" in line for line in step2_elems)
    assert all("[NEW]" not in line for line in step2_elems if '"File"' in line or '"Edit"' in line)
    # Step 3 tags newly appeared popup items [NEW] at the top of the list.
    step3_elems = planner.situations[2].elements
    assert "[NEW]" in step3_elems[0] and "Save As..." in step3_elems[0]


def test_premature_done_rejected_after_failed_or_no_effect_mutating_step() -> None:
    """CR55: Premature done after failed or no-effect mutating step is rejected twice, then fails honestly."""
    no_effect = Outcome("unverified", "nothing changed on screen", effect=EffectStatus.OBSERVED)
    done_call = Call("done", {"message": "All done!"})

    # Planner insists on done 3 times after a NO_EFFECT click -> rejected twice, fails honestly on 3rd.
    planner_stubborn = _ScriptedPlanner(Call("click", {"element": 1, "kind": "left"}), done_call)
    hands = _ProgressHands(no_effect)
    res = Agent(planner_stubborn, hands, _Watch()).run("click submit")
    assert res.end == "fail"
    assert "no effect" in res.message.casefold()
    assert len(planner_stubborn.situations) == 4  # click + 3 done attempts
    assert sum("NOT ACCEPTED" in h for h in planner_stubborn.situations[-1].history) == 2

    # Planner recovers with a successful step after 1st rejection -> ends done!
    ok_observed = Outcome("ok", "dialog opened", effect=EffectStatus.OBSERVED)
    planner_recovers = _ScriptedPlanner(
        Call("click", {"element": 1, "kind": "left"}),
        done_call,
        Call("click", {"element": 2, "kind": "left"}),
        done_call,
    )
    hands_rec = _ProgressHands(no_effect, ok_observed)
    res_rec = Agent(planner_recovers, hands_rec, _Watch()).run("click submit")
    assert res_rec.end == "done"


def test_bounded_ram_resume_note_restores_constraints_and_expires() -> None:
    """CR55: Session keeps a 10-min RAM-only ResumeNote, restores constraints on resume, excludes secrets, and wipes."""
    assert wants_resume("continue")
    assert wants_resume("resume where I left off")
    assert wants_resume("continue la tâche")
    assert not wants_resume("open Notepad")

    sess = Session(Config(), SimpleNamespace(clear_stop=lambda _s=None: None, check_running=lambda: None))  # type: ignore[arg-type]
    sess.audit = SimpleNamespace(begin=lambda *_a, **_kw: None, result=lambda *_a, **_kw: None)  # type: ignore[assignment]
    try:
        step1 = Step(
            1,
            Call("click", {"element": 1, "kind": "left"}),
            Outcome("ok", "opened draft", effect=EffectStatus.OBSERVED),
            0.0,
            10.0,
            target=("Button", "Compose"),
        )
        sess._request_constraints = Constraints().update("draft email to Anna, don't send it")
        sess._remember_resume(
            "draft email to Anna, don't send it",
            "draft email to Anna, don't send it",
            Result("stopped", "Stopped.", [step1]),
            "",
        )
        assert sess._resume_note is not None
        assert "send" in sess._resume_note.constraints.denied
        assert sess._resume_note.completed_steps == ("click Button Compose",)

        # Secret tasks are NEVER stored in ResumeNote.
        pw_step = replace_password(step1)
        sess._remember_resume("type password", "type password", Result("stopped", "Stopped.", [pw_step]), "")
        assert sess._resume_note is None

        # Resuming passes `already` and restores original constraints.
        captured: list[tuple[str, tuple[str, ...], frozenset[str]]] = []

        def fake_carry(goal: str, said: str, _ui: Any, _on_step: Any, _tell: Any, *, already: Any = ()) -> Result:
            c = sess._request_constraints or Constraints()
            captured.append((goal, tuple(already), c.denied))
            return Result("done", "Finished draft.")

        sess._carry_out = fake_carry  # type: ignore[method-assign]
        sess._resume_note = ResumeNote(
            goal="draft email to Anna, don't send it",
            said="draft email to Anna, don't send it",
            completed_steps=("click Button Compose",),
            constraints=Constraints().update("draft email to Anna, don't send it"),
            target_app="",
            saved_at=time.monotonic(),
        )
        res = sess.run_task("continue", SimpleNamespace())  # type: ignore[arg-type]
        assert res.end == "done"
        assert len(captured) == 1
        assert "Already done before interruption" in captured[0][1][0]
        assert "send" in captured[0][2]

        # Expired (>10 min) note refuses cleanly.
        sess._resume_note = ResumeNote(
            goal="old task",
            said="old task",
            completed_steps=("click Button Save",),
            constraints=Constraints(),
            target_app="",
            saved_at=time.monotonic() - RESUME_TTL_S - 5.0,
        )
        expired = sess.run_task("resume", SimpleNamespace())  # type: ignore[arg-type]
        assert expired.end == "fail"
        assert "ten minutes" in expired.message.casefold()
        assert sess._resume_note is None

        # clear_recent_requests clears ResumeNote immediately.
        sess._resume_note = ResumeNote("x", "x", ("click",), Constraints(), "", time.monotonic())
        sess.clear_recent_requests()
        assert sess._resume_note is None
    finally:
        sess.close()


def replace_password(step: Step) -> Step:
    """Return a copy of ``step`` flagged as targeting a password field."""
    return Step(
        step.number,
        step.call,
        step.outcome,
        step.plan_ms,
        step.act_ms,
        step.target,
        step.mode,
        password=True,
    )
