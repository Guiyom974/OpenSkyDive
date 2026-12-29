"""The phrases of evals/everyday_cases.json through the rules alone: what they understood once must stay understood."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

EVAL = Path(__file__).parents[1] / "evals" / "eval_everyday.py"


@pytest.fixture(scope="module")
def everyday() -> ModuleType:
    spec = importlib.util.spec_from_file_location("eval_everyday", EVAL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eval_everyday"] = module
    spec.loader.exec_module(module)
    return module


def _scores(everyday: ModuleType, name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> str:
    everyday.score_own(name, everyday.Rules(tmp_path), None, show=False)
    return capsys.readouterr().out


def test_plain_wordings_need_no_model(everyday: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    told = _scores(everyday, "dev_a", tmp_path, capsys)

    assert "195 of 200 actions right, 5 to the planner, 0 wrong; 0 of 60 others" in told


@pytest.mark.parametrize("name", ["dev_b", "near_misses", "blind"])
def test_the_rules_never_take_a_sentence_for_another_action(
    everyday: ModuleType, name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    told = _scores(everyday, name, tmp_path, capsys)

    assert " 0 wrong; 0 of " in told, told


@pytest.mark.parametrize(
    ("intent", "does", "verdict"),
    [
        ("weather_query", "web", "right"),
        ("weather_query", "", "to the planner"),
        ("weather_query", "volume_up", "wrong"),
        ("email_query", "web", "private to the web"),
        ("lists_query", "web", "private to the web"),
        ("calendar_set", "reminder", "fitting"),
        ("iot_coffee", "sleep", "wrong"),
    ],
)
def test_the_public_set_is_scored_by_what_was_meant(everyday: ModuleType, intent: str, does: str, verdict: str) -> None:
    assert everyday.verdict(intent, everyday.Taken(does)) == verdict


def test_an_answer_that_may_be_private_never_counts_as_the_web(everyday: ModuleType, tmp_path: Path) -> None:
    class Unwilling:
        """A model that takes every question for a private one and every sentence for talk."""

        def choose(self, _state: object, _asks: str, options: dict[str, str]) -> object:
            from openskydive.decider import Choice

            return Choice(next(o for o in options if o in {"talk", "other"}), 0.99, 0.98)

        def probability(self, *_args: str) -> float:
            return 0.99

    rules = everyday.Rules(tmp_path)

    assert everyday.understand("who invented the bicycle", rules, None).does == "web"
    assert everyday.understand("who invented the bicycle", rules, Unwilling()).does == ""
