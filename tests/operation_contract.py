"""Fake-only conformance checks for the operation contract of the third review (round 3, R10).

Every route that changes the desktop must produce one record per action it carries out: the policy's decision, the
owner's approval when one was asked for, the admission at the native call that sends the input, and the outcome's
effect. This fixture checks the six invariants of Astra's section 5.4 on the records that the real decision, question
and dispatch methods of a route produce:

1. Every admitted operation has a decision.
2. Policy and active task revision agree.
3. An approval belongs to its exact operation.
4. A refusal produces no admission.
5. An obsolete proposal produces no admission.
6. Unknown effects prevent automatic continuation (the review latch).

It additionally checks that a strict question was answered by the owner at the computer. The fixture is independent of
the policy rules: it verifies the recorded lifecycle, never reproduces policy logic.

:class:`Recorder` is the test-side instrument for real routes. It wraps a route's policy (every verdict becomes a
decision), its interface (a yes becomes an approval of the pending operation), the native input objects of a desktop
(the
first click, press, write, hold, drag or wheel is the admission point) and ``Desktop.perform`` (which opens the
operation with the call and closes it with the outcome's effect). Routes that call a watch or a scheduled request
directly use :meth:`Recorder.run` for the same opening and closing around their own dispatch object.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from openskydive.desktop import EffectStatus, Outcome
from openskydive.inbox import TaskControl, Version
from openskydive.policy import Policy, Tier, Verdict
from openskydive.tools import Call

T = TypeVar("T")

#: The fourteen execution routes of the third review's 5.1 matrix, each of which must have its own recorded trace.
ROUTES: tuple[str, ...] = (
    "planned",
    "quick",
    "replay",
    "repeat",
    "hold",
    "preview",
    "background",
    "watch",
    "macro",
    "routine",
    "workflow",
    "mcp",
    "phone",
    "schedule",
)

# The native calls that change the desktop. The first of them that a step reaches is the step's admission point.
_DISPATCH = frozenset(
    {
        "click",
        "press",
        "type_text",
        "hold",
        "drag",
        "wheel",
        "draw_path",
        "set_value",
        "set_range_value",
        "activate",
        "focus",
        "scroll",
    }
)


@dataclass(frozen=True, slots=True)
class Operation:
    """One action proposed under one revision of one task: the identity an approval and an admission bind to."""

    call: Call
    version: Version
    number: int = 0


@dataclass
class Record:
    """A non-sensitive operation record collected by the recorder."""

    operation: Operation
    route: str
    policy_revision: int
    constraints_revision: int
    tier: Tier
    origin: str
    answered_by_owner: bool = False
    local_physical: bool = False
    approved_operation: Operation | None = None
    admitted: bool = False
    admission_revision: int | None = None
    approved_count: int = 0
    effect: EffectStatus | None = None


class Contract:
    """Assert the shared execution invariants across fake routes."""

    def __init__(self) -> None:
        """Start a fresh contract trace."""
        self.records: list[Record] = []
        self.review = False
        # The revision of the task that is current now; an operation of an older revision can no longer be admitted.
        self.current: Version | None = None

    def decision(
        self,
        operation: Operation,
        route: str,
        tier: Tier,
        *,
        policy_revision: int,
        constraints_revision: int,
        origin: str = "",
    ) -> Record:
        """Record the policy verdict before admission."""
        assert not any(r.operation is operation for r in self.records)
        record = Record(operation, route, policy_revision, constraints_revision, tier, origin)
        self.records.append(record)
        return record

    def approve(self, record: Record, operation: Operation, *, physical: bool) -> None:
        """Record an explicit current owner approval."""
        assert any(item is record for item in self.records)
        assert record.tier in {Tier.ASK, Tier.ASK_STRICT}
        assert record.operation == operation
        assert record.approved_count == 0
        assert not record.admitted

        record.approved_operation = operation
        record.approved_count = 1
        record.answered_by_owner = True
        record.local_physical = physical

    def admit(self, record: Record, revision: int) -> None:
        """Check all required authorization conditions at the fake dispatch boundary."""
        assert not self.review
        assert any(item is record for item in self.records)
        assert not record.admitted
        assert record.tier is not Tier.REFUSE

        expected = record.operation.version.revision
        assert revision == expected
        assert record.policy_revision == expected
        assert record.constraints_revision == expected
        if self.current is not None:
            assert self.current.task_id == record.operation.version.task_id
            assert revision == self.current.revision, "an obsolete proposal is never admitted"

        if record.tier in {Tier.ASK, Tier.ASK_STRICT}:
            assert record.answered_by_owner
            assert record.approved_count == 1
            assert record.approved_operation == record.operation

        if record.tier is Tier.ASK_STRICT:
            assert record.local_physical

        record.admitted = True
        record.admission_revision = revision

    def finish(self, record: Record, effect: EffectStatus) -> None:
        """Complete the recorded operation and latch uncertain results."""
        assert record.effect is None
        if record.admitted:
            assert effect is not EffectStatus.NOT_DISPATCHED
        else:
            assert effect is EffectStatus.NOT_DISPATCHED

        record.effect = effect
        if effect is EffectStatus.UNKNOWN:
            self.review = True

    def assert_complete(self) -> None:
        """Check that every proposal has a terminal classification."""
        for record in self.records:
            assert record.effect is not None

            if record.tier is Tier.REFUSE:
                assert not record.admitted

            if record.admitted:
                assert record.admission_revision == record.operation.version.revision

            if record.approved_operation is not None:
                assert record.approved_operation == record.operation


@dataclass
class _Pending:
    """One operation that is open between the call it carries and its outcome."""

    operation: Operation
    record: Record | None = None


class _RecordingPolicy:
    """Delegates to the real policy and hands every verdict it makes to the recorder."""

    def __init__(self, inner: Policy, recorder: Recorder) -> None:
        """Wrap ``inner`` for ``recorder``."""
        self._inner, self._recorder = inner, recorder

    @property
    def inner(self) -> Policy:
        """The real policy behind this wrapper."""
        return self._inner

    def for_round(self) -> Any:
        """Return a wrapped policy for one more round of a repeat."""
        return _RecordingPolicy(self._inner.for_round(), self._recorder)

    def __getattr__(self, name: str) -> Any:
        """Pass everything else to the real policy; wrap a verdict-returning method so its verdict is recorded."""
        attr = getattr(self._inner, name)
        if name.startswith("_") or not callable(attr):
            return attr
        origin = getattr(self._inner, "origin", "")

        def call(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)
            if isinstance(result, Verdict):
                self._recorder._verdict(result, origin)
            return result

        return call


class _RecordingInterface:
    """Delegates to the real interface and tells the recorder when the owner said yes to a question."""

    def __init__(self, inner: Any, recorder: Recorder) -> None:
        """Wrap ``inner`` for ``recorder``."""
        self._inner, self._recorder = inner, recorder

    def confirm(self, question: Any) -> bool:
        """Ask the real interface; a yes approves the pending operation of this route."""
        approved = bool(self._inner.confirm(question))
        if approved:
            self._recorder._approved()
        return approved

    def __getattr__(self, name: str) -> Any:
        """Pass every other interface method to the real interface."""
        return getattr(self._inner, name)


class _Dispatch:
    """Wraps the native input objects of a desktop; the first native input of a step is its admission point."""

    def __init__(self, inner: Any, recorder: Recorder) -> None:
        """Wrap ``inner`` (UI Automation, the inputs or a watch's UI Automation) for ``recorder``."""
        self._inner, self._recorder = inner, recorder

    def __getattr__(self, name: str) -> Any:
        """Pass reads and posts through; a dispatch call is admitted before it reaches the real object."""
        attr = getattr(self._inner, name)
        if name in _DISPATCH and callable(attr):

            def send(*args: Any, **kwargs: Any) -> Any:
                self._recorder._admit()
                return attr(*args, **kwargs)

            return send
        return attr


class PolicyFactory:
    """Stands in for a module's ``Policy`` name so that every policy built there reports to the recorder."""

    def __init__(self, recorder: Recorder) -> None:
        """Wrap policies for ``recorder``."""
        self._recorder = recorder

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Build a real policy and wrap it."""
        return self._recorder.wrap_policy(Policy(*args, **kwargs))

    def for_agent(self, *args: Any, **kwargs: Any) -> Any:
        """Build a real agent policy and wrap it."""
        return self._recorder.wrap_policy(Policy.for_agent(*args, **kwargs))


class Recorder:
    """Records the operation lifecycle of one real route at its decision, question and dispatch seams."""

    def __init__(
        self,
        contract: Contract,
        route: str,
        *,
        control: TaskControl | None = None,
        origin: str = "",
        physical: bool = True,
    ) -> None:
        """Prepare to record one route of ``contract``.

        ``control`` gives each operation the task's current revision; without it, revision 0 stands for the route.
        ``physical`` is whether this test's interface stands for the owner at the computer (a remote or agent answer
        would set it ``False``).
        """
        self.contract, self.route = contract, route
        self.control, self.origin, self.physical = control, origin, physical
        self._stack: list[_Pending] = []
        self._count = 0

    # --- wrapping the real objects ------------------------------------------------------------------------------------

    def wrap_policy(self, policy: Any) -> Any:
        """Return ``policy`` wrapped so that each of its verdicts is a recorded decision (idempotent)."""
        return policy if isinstance(policy, _RecordingPolicy) else _RecordingPolicy(policy, self)

    def wrap_interface(self, interface: Any) -> Any:
        """Return ``interface`` wrapped so that a yes approves the pending operation (idempotent)."""
        return interface if isinstance(interface, _RecordingInterface) else _RecordingInterface(interface, self)

    def wrap_uia(self, uia: Any) -> Any:
        """Return a watch's or a desktop's UI Automation wrapped so that its pattern calls are admissions."""
        return uia if isinstance(uia, _Dispatch) else _Dispatch(uia, self)

    def policy_factory(self) -> PolicyFactory:
        """Return a stand-in for a module's ``Policy`` name that wraps every policy it builds."""
        return PolicyFactory(self)

    def attach(self, desk: Any) -> Any:
        """Instrument a desktop: its policy, interface, native input objects and ``perform`` (idempotent)."""
        if getattr(desk, "_contract_recorder", None) is self:
            return desk
        desk._policy = self.wrap_policy(desk._policy)
        desk._ui = self.wrap_interface(desk._ui)
        desk._uia = self.wrap_uia(desk._uia)
        desk._inputs = self.wrap_uia(desk._inputs)
        original = desk.perform

        def perform(call: Call, seen: Any, goal: str) -> Outcome:
            self._begin(call)
            try:
                outcome = original(call, seen, goal)
            except BaseException:
                self._end_error()
                raise
            self._end(outcome)
            return outcome

        desk.perform = perform
        desk._contract_recorder = self
        return desk

    def run(self, call: Call, action: Callable[[], T]) -> T:
        """Run one operation of a route that does not pass through ``Desktop.perform`` (a watch trigger).

        The call opens the operation; the ``Outcome`` that ``action`` returns (or the error it raises) closes it.
        """
        self._begin(call)
        try:
            result = action()
        except BaseException:
            self._end_error()
            raise
        if isinstance(result, Outcome):
            self._end(result)
        else:
            self._end_error()
        return result

    # --- the seams ----------------------------------------------------------------------------------------------------

    def _begin(self, call: Call) -> None:
        """Open an operation for ``call`` under the task's current revision."""
        self._count += 1
        version = self.control.version if self.control is not None else Version(0, "route")
        self._stack.append(_Pending(Operation(call, version, self._count)))

    def _verdict(self, verdict: Verdict, policy_origin: str) -> None:
        """Record the policy verdict as the decision of the operation that is open."""
        if not self._stack or self._stack[-1].record is not None:
            return
        pending = self._stack[-1]
        version = pending.operation.version
        self._stack[-1].record = self.contract.decision(
            pending.operation,
            self.route,
            verdict.tier,
            policy_revision=version.revision,
            constraints_revision=version.revision,
            origin=self.origin or policy_origin,
        )

    def _approved(self) -> None:
        """Record an owner's yes as the approval of the operation that is open."""
        if not self._stack or self._stack[-1].record is None:
            return
        pending = self._stack[-1]
        record = pending.record
        if record is not None and record.tier in {Tier.ASK, Tier.ASK_STRICT} and not record.answered_by_owner:
            self.contract.approve(record, pending.operation, physical=self.physical)

    def _admit(self) -> None:
        """Admit the open operation at the native call that is about to send input."""
        pending = self._stack[-1] if self._stack else None
        if pending is None or pending.record is None:
            raise AssertionError(f"{self.route}: input was sent with no policy decision")
        if not pending.record.admitted:
            self.contract.admit(pending.record, pending.operation.version.revision)

    def _end(self, outcome: Outcome) -> None:
        """Close the open operation with ``outcome``'s effect."""
        pending = self._stack.pop()
        if pending.record is not None:
            self.contract.finish(pending.record, outcome.effect)

    def _end_error(self) -> None:
        """Close the open operation after an error: unknown once admitted, not dispatched before."""
        if not self._stack:
            return
        pending = self._stack.pop()
        if pending.record is not None:
            effect = EffectStatus.UNKNOWN if pending.record.admitted else EffectStatus.NOT_DISPATCHED
            self.contract.finish(pending.record, effect)
