"""Strict replies, plans, field evidence and the batch validators (round 3, R16)."""

from __future__ import annotations

import pytest

from conftest import element, snapshot, window
from openskydive.batch import bind, eligible, identity, planning_limit, rebind, remaining_valid
from openskydive.config import Config
from openskydive.tools import Call, Choices, InvalidCallError, plan_schema, strict_json, validate_plan


def test_repeated_json_key_rejected() -> None:
    with pytest.raises(InvalidCallError):
        strict_json('{"actions":[],"actions":[]}')


def test_nested_repeated_json_key_rejected() -> None:
    with pytest.raises(InvalidCallError):
        strict_json('{"action":{"tool":"write","tool":"write"}}')


def test_nonstandard_json_number_rejected() -> None:
    with pytest.raises(InvalidCallError):
        strict_json('{"value":NaN}')


def test_an_oversized_or_malformed_reply_is_rejected() -> None:
    with pytest.raises(InvalidCallError):
        strict_json("x" * 64_001)
    with pytest.raises(InvalidCallError):
        strict_json("{not json")
    assert strict_json('{"actions":[]}') == {"actions": []}


def field(number: int, name: str, value: str = ""):
    return element(
        "Edit",
        name,
        id=number,
        runtime_id=(1, number),
        automation_id=f"field-{number}",
        parent_identity=(20,),
        value=value,
        value_complete=True,
        patterns=frozenset({"Value"}),
    )


def write(number: int) -> Call:
    return Call("write", {"element": number, "text": "Example", "mode": "replace"})


def test_batch_rejects_incomplete_value() -> None:
    from dataclasses import replace

    seen = snapshot(replace(field(1, "First"), value_complete=False), field(2, "Last"))
    with pytest.raises(ValueError):
        bind((write(1), write(2)), seen)


def test_batch_detects_changed_remaining_value() -> None:
    before = snapshot(field(1, "First"), field(2, "Last"))
    writes = bind((write(1), write(2)), before)
    after = snapshot(field(1, "First", "Example"), field(2, "Last", "Automatically filled"))

    assert rebind(writes[1], after) is None


def test_batch_survives_numeric_renumbering() -> None:
    from dataclasses import replace

    before = snapshot(field(1, "First"), field(2, "Last"))
    writes = bind((write(1), write(2)), before)
    after = snapshot(replace(field(2, "Last"), id=9))

    assert rebind(writes[1], after) is not None
    assert rebind(writes[1], after).args["element"] == 9


def test_batch_rejects_duplicate_target() -> None:
    before = snapshot(field(1, "First"), field(2, "Last"))
    with pytest.raises(ValueError):
        bind((write(1), write(1)), before)


def test_batch_rejects_a_popup_and_a_disabled_or_read_only_field() -> None:
    from dataclasses import replace

    before = snapshot(field(1, "First"), field(2, "Last"))
    with pytest.raises(ValueError):
        bind((write(1), Call("write", {"element": 1, "text": "Two", "mode": "append"})), before)
    popup = snapshot(field(1, "First"), field(2, "Last"))
    writes = bind((write(1), write(2)), popup)
    assert not remaining_valid((writes[0],), snapshot(*[replace(field(2, "Last"), in_popup=True)]))


def test_the_remaining_fields_are_all_still_valid_only_when_every_field_is_unchanged() -> None:
    before = snapshot(field(1, "First"), field(2, "Last"))
    writes = bind((write(1), write(2)), before)
    unchanged = snapshot(field(1, "First"), field(2, "Last"))
    assert remaining_valid(writes, unchanged)
    changed = snapshot(field(1, "First"), field(2, "Last", "Other"))
    assert not remaining_valid(writes, changed)


def test_eligibility_needs_a_complete_value_and_every_identity() -> None:
    good = field(1, "First", "x")
    assert eligible(good)
    assert not eligible(element("Button", "Save", runtime_id=(1,), automation_id="a", parent_identity=(2,)))
    for broken in (
        element("Edit", "First", runtime_id=(), automation_id="a", parent_identity=(2,)),
        element("Edit", "First", runtime_id=(1,), automation_id="", parent_identity=(2,)),
        element("Edit", "First", runtime_id=(1,), automation_id="a", parent_identity=()),
    ):
        assert not eligible(broken)


def test_the_planning_limit_stays_one_until_the_forms_are_qualified() -> None:
    seen = snapshot(field(1, "First"), field(2, "Last"), active=window("Form", "forms.exe"))
    forms = frozenset({"forms.exe"})
    # The product configuration itself: plan_ahead 1 and no qualified forms (round 3, R16).
    config = Config()
    assert config.plan_ahead == 1 and config.local_forms == frozenset()
    assert (
        planning_limit(
            seen, config.plan_ahead, local_forms=config.local_forms, acting=True, background=False, sensitive=False
        )
        == 1
    )
    assert planning_limit(seen, 3, local_forms=frozenset(), acting=True, background=False, sensitive=False) == 1
    assert planning_limit(seen, 3, local_forms=forms, acting=True, background=False, sensitive=False) == 2, (
        "two eligible fields in a qualified form may be planned together"
    )
    assert planning_limit(seen, 3, local_forms=forms, acting=False, background=False, sensitive=False) == 1
    assert planning_limit(seen, 3, local_forms=forms, acting=True, background=True, sensitive=False) == 1
    assert planning_limit(seen, 3, local_forms=forms, acting=True, background=False, sensitive=True) == 1


def test_a_bounded_parent_lookup_is_the_identity_of_the_parent() -> None:
    seen = snapshot(field(1, "First"))
    got = identity(seen, field(1, "First"))
    assert got.parent_identity == (20,) and got.automation_id == "field-1"
    with pytest.raises(ValueError):
        identity(seen, element("Button", "Save"))


def _choices() -> Choices:
    return Choices(elements={'Button "Save" [1]': 1, 'Edit "First" [2]': 2}, fields={'Edit "First" [2]': 2})


def test_plan_schema_binds_the_array_to_the_limit_and_the_screen() -> None:
    schema = plan_schema(_choices(), 2)
    actions = schema["properties"]["actions"]
    assert actions["maxItems"] == 2 and actions["minItems"] == 1 and actions["type"] == "array"
    with pytest.raises(InvalidCallError):
        plan_schema(_choices(), 4)
    with pytest.raises(InvalidCallError):
        plan_schema(_choices(), 0)


def test_a_whole_plan_is_validated_before_any_member_may_run() -> None:
    plan = (
        '{"thought":"two fields","actions":['
        '{"thought":"a","action":{"tool":"write","element":"Edit \\"First\\" [2]","text":"Example","mode":"replace"}},'
        '{"action":{"tool":"done","message":"filled"}}]}'
    )
    calls = validate_plan(strict_json(plan), _choices(), 3)
    assert [call.tool for call in calls] == ["write", "done"]
    assert calls[0].thought == "a"
    with pytest.raises(InvalidCallError):
        validate_plan(plan, _choices(), 1), "more members than the limit"
    with pytest.raises(InvalidCallError):
        validate_plan('{"thought":"x","actions":[]}', _choices(), 3)
    with pytest.raises(InvalidCallError):
        validate_plan('{"actions":[{"action":{"tool":"paint"}}]}', _choices(), 3)


def test_next_plan_returns_every_member_in_order() -> None:
    from openskydive.planner import Planner, Situation

    planner = object.__new__(Planner)
    planner._thought = True
    planner._system = "S"
    schema_seen: list[dict] = []

    def fake_chat(system: str, user: str, max_tokens: int, schema=None, extra_check=None) -> str:
        schema_seen.append(schema)
        return (
            '{"thought":"plan","actions":['
            '{"thought":"a","action":{"tool":"click","element":"Button \\"Save\\" [1]","kind":"left"}},'
            '{"action":{"tool":"done","message":"saved"}}]}'
        )

    planner._chat = fake_chat  # type: ignore[method-assign]
    situation = Situation("save", [], [], [], [], _choices())
    calls = planner.next_plan(situation, 2)
    assert [call.tool for call in calls] == ["click", "done"]
    assert schema_seen[0]["properties"]["actions"]["maxItems"] == 2


def test_office_arguments_are_still_rejected_when_a_key_is_repeated() -> None:
    from openskydive.office import OfficeValidationError, parse_and_validate

    with pytest.raises(OfficeValidationError):
        parse_and_validate("sort", '{"column":"A","order":"desc","order":"asc"}')
    with pytest.raises(OfficeValidationError):
        parse_and_validate("sort", '{"column":NaN}')
