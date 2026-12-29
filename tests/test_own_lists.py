"""Lists the owner keeps by voice: what goes on them, what comes off, and what is no list of theirs."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from openskydive import own_lists
from openskydive.app import App
from openskydive.own_lists import MAX_ITEMS, OwnLists


@pytest.fixture
def lists(tmp_path: Path) -> OwnLists:
    return OwnLists(tmp_path / "lists.json")


@pytest.fixture
def full(lists: OwnLists) -> OwnLists:
    """A shopping list and a to-do list; the to-do list was used last."""
    for said in ("add milk, eggs and rye bread to my shopping list", "put call the Dentist on my to-do list"):
        assert lists.handle(said)
    return lists


def items(lists: OwnLists, name: str = "shopping") -> list[str]:
    return lists.items(name)


@pytest.mark.parametrize(
    ("said", "name", "wanted"),
    [
        ("add milk to my shopping list", "shopping", ["milk"]),
        ("Add Milk, eggs and rye bread to the grocery list please", "shopping", ["Milk", "eggs", "rye bread"]),
        ("could you put some oranges on my shopping list", "shopping", ["oranges"]),
        ("on my grocery list please add oranges", "shopping", ["oranges"]),
        ("add to my shopping list: butter and a bottle of wine", "shopping", ["butter", "a bottle of wine"]),
        ("add grocery shopping to my to do list", "to do", ["grocery shopping"]),
        ("add call Paul and book the table to my to-do list", "to do", ["call Paul and book the table"]),
        ("add car service to my list of things to do today", "to do", ["car service"]),
        ("put clean the dog on my cleaning list", "cleaning", ["clean the dog"]),
        ("add butter to my list", "", ["butter"]),
        ("add bread to shopping list", "shopping", ["bread"]),
        ("add Gloria to my list of clients", "clients", ["Gloria"]),
        ("hey siri add milk to my shopping list", "shopping", ["milk"]),
        ("ajoute du lait à ma liste de courses", "shopping", ["lait"]),
        ("ajouter des oranges sur ma liste d'épicerie s'il vous plaît", "shopping", ["oranges"]),
        ("mets du lait, des œufs et du beurre sur la liste de courses", "shopping", ["lait", "œufs", "beurre"]),
        ("ajoute appeler Paul à ma liste de choses à faire", "to do", ["appeler Paul"]),
        ("sur ma liste de courses ajoute du pain", "shopping", ["pain"]),
        ("rajoute un pull à ma liste de souhaits", "souhaits", ["un pull"]),
    ],
)
def test_things_are_put_on_a_list(lists: OwnLists, said: str, name: str, wanted: list[str]) -> None:
    answer = lists.handle(said)
    assert answer is not None and wanted[0] in answer
    assert items(lists, name) == wanted


def test_a_thing_is_put_on_a_list_once(full: OwnLists) -> None:
    answer = full.handle("add some Milk to my shopping list")
    assert answer is not None and "Already" in answer
    assert items(full) == ["milk", "eggs", "rye bread"]


@pytest.mark.parametrize(
    "said",
    [
        "what's on my shopping list",
        "show me my shopping list",
        "read me back what's on my shopping list",
        "my shopping list",
        "give me the shopping list",
        "let me see the grocery list",
        "is there anything on my shopping list",
        "how many things are on my shopping list",
        "qu'est-ce qu'il y a sur ma liste de courses",
        "montre-moi la liste de courses",
        "relisez-moi ce qu'il y a sur ma liste de courses",
        "y a quoi sur ma liste de courses",
        "ma liste de courses",
    ],
)
def test_a_list_is_read(full: OwnLists, said: str) -> None:
    answer = full.handle(said)
    assert answer is not None and all(word in answer for word in ("milk", "eggs", "rye bread")), answer
    assert "Dentist" not in answer


def test_the_list_without_a_name_is_the_one_used_last(full: OwnLists) -> None:
    assert "Dentist" in (full.handle("what's on the list") or "")
    assert full.handle("add buy stamps to the list")
    assert items(full, "to do") == ["call the Dentist", "buy stamps"]


def test_all_lists_are_told(full: OwnLists) -> None:
    asked = (
        "what lists do I have ; show me all my lists ; tell me the names of my lists ; which lists are open ;"
        "quelles sont mes listes ; donne-moi les noms de mes listes ; quelles listes ai-je"
    )
    for said in asked.split(";"):
        answer = full.handle(said)
        assert answer is not None and "3" in answer and "1" in answer, said


@pytest.mark.parametrize(
    ("said", "word"),
    [
        ("is milk on my shopping list", "Yes"),
        ("do I have butter on my shopping list", "No"),
        ("est-ce qu'il y a des eggs sur ma liste de courses", "Oui"),
        ("did I put bread on the shopping list", "Yes"),
    ],
)
def test_whether_something_is_on_a_list(full: OwnLists, said: str, word: str) -> None:
    assert (full.handle(said) or "").startswith(word)


@pytest.mark.parametrize(
    ("said", "left"),
    [
        ("remove milk from my shopping list", ["eggs", "rye bread"]),
        ("take the eggs off the shopping list", ["milk", "rye bread"]),
        ("cross bread off my shopping list", ["milk", "eggs"]),
        ("remove an egg from the grocery list", ["milk", "rye bread"]),
        ("remove milk and eggs from my shopping list", ["rye bread"]),
        ("remove item 2 from my shopping list", ["milk", "rye bread"]),
        ("delete the last item from my shopping list", ["milk", "eggs"]),
        ("enlève le milk de ma liste de courses", ["eggs", "rye bread"]),
        ("raye eggs de la liste de courses", ["milk", "rye bread"]),
    ],
)
def test_things_are_taken_off_a_list(full: OwnLists, said: str, left: list[str]) -> None:
    assert full.handle(said) is not None
    assert items(full) == left


def test_what_is_not_on_the_list_is_said(full: OwnLists) -> None:
    assert "cheese" in (full.handle("remove cheese from my shopping list") or "")
    assert items(full) == ["milk", "eggs", "rye bread"]


@pytest.mark.parametrize(
    "said",
    [
        "clear my shopping list",
        "delete my shopping list",
        "remove everything from my shopping list",
        "erase the grocery list",
        "vide ma liste de courses",
        "supprime la liste de courses",
        "I want you to delete my shopping list",
    ],
)
def test_a_list_that_was_emptied_can_be_brought_back(full: OwnLists, said: str) -> None:
    answer = full.handle(said)
    assert answer is not None and items(full) == []
    assert items(full, "to do") == ["call the Dentist"]
    assert full.handle("bring back my shopping list")
    assert items(full) == ["milk", "eggs", "rye bread"]


def test_bringing_back_keeps_what_was_added_since(full: OwnLists) -> None:
    for said in ("clear my shopping list", "add milk and tea to my shopping list", "restore the shopping list"):
        assert full.handle(said)
    assert items(full) == ["milk", "eggs", "rye bread", "tea"]


def test_which_list_to_delete_is_asked_and_never_guessed(full: OwnLists) -> None:
    answer = full.handle("delete the list")
    assert answer is not None and answer.endswith("?") and "shopping" in answer and "to-do" in answer
    assert items(full) and items(full, "to do")


def test_the_answer_to_which_list_is_understood(full: OwnLists) -> None:
    assert full.handle("delete the list")
    assert "deleted" in (full.handle("the shopping one") or "")
    assert items(full) == [] and items(full, "to do") == ["call the Dentist"]


def test_another_request_ends_the_question(full: OwnLists) -> None:
    assert full.handle("delete the list")
    assert full.handle("scroll down the page") is None
    assert "milk" in (full.handle("the shopping list please, what's on it") or "milk")
    assert items(full) and items(full, "to do")


def test_a_list_is_started(lists: OwnLists) -> None:
    assert lists.handle("make a packing list")
    assert "packing" in (lists.handle("what lists do I have") or "")
    assert lists.handle("add socks to the packing list")
    assert items(lists, "packing") == ["socks"]
    assert lists.handle("create a new list called holidays with sun cream and a hat")
    assert items(lists, "holidays") == ["sun cream", "a hat"]
    assert lists.handle("crée une liste de cadeaux")
    assert lists.handle("ajoute un livre à la liste de cadeaux")
    assert items(lists, "cadeaux") == ["un livre"]


def test_a_new_list_is_asked_for_its_name(lists: OwnLists) -> None:
    answer = lists.handle("create a new list please")
    assert answer is not None and answer.endswith("?")
    assert lists.handle("camping gear")
    assert lists.names() == ["camping gear"]
    assert (lists.handle("commence une nouvelle liste") or "").endswith("?")
    assert lists.handle("cadeaux de Noël")
    assert lists.names() == ["camping gear", "cadeaux de noel"]


def test_a_request_is_no_name_for_a_list(lists: OwnLists) -> None:
    for said in ("open Spotify", "turn the volume down", "never mind", "what is the capital of Peru anyway", "stop"):
        assert lists.handle("create a new list")
        lists.handle(said)
        assert lists.names() == [], said


def test_an_empty_list_is_said(lists: OwnLists) -> None:
    assert "nothing" in (lists.handle("what's on my shopping list") or "").casefold()
    assert "no lists" in (lists.handle("what lists do I have") or "").casefold()


OTHERS = """
add this song to my playlist | add a contact to my friends list | add milk | add Anna to the guest list in Excel |
add a row to the list | delete the list | what's on the list | add butter to the list | remove item 2 from the list |
make a list of all the open windows | make a numbered list | create a bulleted list | turn this into a list |
list my files | list the open windows | show me the list of apps | open the task list in Todoist |
add this to my shopping list | put that on my to-do list | add milk to my shopping list on Amazon |
add milk to my shopping list and open Spotify | send my shopping list to Anna | print my shopping list |
email the to-do list to Paul | scroll down the list | select the first item in the list | sort the list |
what is the longest list in Python | add Paul to my contact list | show my price list | check my mailing list |
fais une liste des applications ouvertes | mets la liste en gras | ajoute ça à ma liste de courses |
ajoute cette chanson à ma liste de lecture | envoie la liste de courses à Marc | ouvre la liste déroulante |
supprime la liste | ajoute une ligne à la liste | what is a shopping list | how do I make a shopping list |
make a list | create a list | is there a contact named Allen in my list | do I have any reminders on my list |
add a new email contact to my list | sort my lists | what are linked lists | add bread to guest list |
show me the lists in this document | bulleted lists
"""


@pytest.mark.parametrize("said", [one.strip() for one in OTHERS.replace("\n", " ").split("|")])
def test_other_requests_are_left_alone(lists: OwnLists, said: str) -> None:
    assert lists.handle(said) is None, said
    assert not lists.names()


def test_two_requests_in_one_are_not_one_item(full: OwnLists) -> None:
    assert full.handle("on my shopping list add oranges and open Spotify") is None
    assert items(full) == ["milk", "eggs", "rye bread"]


def test_a_secret_is_not_kept(lists: OwnLists) -> None:
    answer = lists.handle("add password: hunter2 to my to-do list")
    assert answer is not None and "password" in answer
    assert items(lists, "to do") == []


def test_a_list_has_an_end(lists: OwnLists) -> None:
    for number in range(MAX_ITEMS):
        assert lists.handle(f"add thing {number} to my to-do list")
    answer = lists.handle("add one more thing to my to-do list")
    assert answer is not None and "full" in answer
    assert len(items(lists, "to do")) == MAX_ITEMS


def test_a_damaged_file_is_set_aside(tmp_path: Path) -> None:
    path = tmp_path / "lists.json"
    path.write_text("{ not json", encoding="utf-8")
    lists = OwnLists(path)
    assert lists.handle("add milk to my shopping list")
    assert items(lists) == ["milk"]
    assert len(list(tmp_path.glob("*.damaged-*"))) == 1


def test_a_foreign_file_cannot_bring_in_anything_but_words(tmp_path: Path) -> None:
    path = tmp_path / "lists.json"
    path.write_text(json.dumps({"lists": {"shopping": ["milk", 3, None, {"a": 1}, "x" * 5000]}}), encoding="utf-8")
    kept = OwnLists(path).items("shopping")
    assert kept[0] == "milk" and len(kept) == 2 and len(kept[1]) <= 120


def test_the_lists_survive_a_restart(full: OwnLists, tmp_path: Path) -> None:
    again = OwnLists(tmp_path / "lists.json")
    assert again.items("shopping") == ["milk", "eggs", "rye bread"]
    assert again.clear() == 4 and again.names() == []


@pytest.mark.parametrize("said", ["", "list", "my list", "?" * 50, "add " + "very " * 400 + "long to my list"])
def test_odd_input_does_no_harm(lists: OwnLists, said: str) -> None:
    lists.handle(said)
    assert not lists.items("shopping")


def test_the_app_answers_and_forgets_with_the_rest(full: OwnLists) -> None:
    app = App.__new__(App)
    app._lists = full
    assert app._list_command("what's on my shopping list") == "Your shopping list: milk, eggs and rye bread."
    assert app._list_command("scroll down") is None
    app._forget_what_was_kept()
    assert full.names() == []


def test_a_file_that_is_held_is_named_and_the_rest_still_goes(
    full: OwnLists, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, unlink, gone = App.__new__(App), Path.unlink, []
    app._reminders = cast(Any, SimpleNamespace(clear=lambda: gone.append("reminders")))
    app._lists = full
    app.session = cast(
        Any,
        SimpleNamespace(experience=None, clear_recent_requests=lambda: None, forget_names=lambda: gone.append("names")),
    )
    app._history = None

    def held(path: Path, missing_ok: bool = False) -> None:
        if path.name == "lists.json":
            raise PermissionError(13, "in use")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", held)
    monkeypatch.setattr("openskydive.app.LOG_DIR", tmp_path / "log")
    monkeypatch.setattr("openskydive.app.HISTORY_PICTURES_DIR", tmp_path / "pictures")
    told = app._wipe_history_from_settings()
    assert gone == ["reminders", "names"]
    assert "could not delete your lists" in told and "reminders" not in told
    monkeypatch.setattr(Path, "unlink", unlink)
    assert "could not" not in app._wipe_history_from_settings()
    assert full.names() == []


def test_an_app_without_lists_leaves_the_request_to_others() -> None:
    app = App.__new__(App)
    assert app._list_command("add milk to my shopping list") is None
    app._forget_what_was_kept()


@pytest.mark.parametrize(
    ("said", "left"),
    [
        ("take the milk off", ["eggs", "rye bread"]),
        ("remove the eggs again", ["milk", "rye bread"]),
        ("Actually, delete the last one", ["milk", "eggs"]),
        ("enlève les eggs", ["milk", "rye bread"]),
        ("add butter", ["milk", "eggs", "rye bread", "butter"]),
        ("also add butter and jam", ["milk", "eggs", "rye bread", "butter", "jam"]),
        ("and butter too", ["milk", "eggs", "rye bread", "butter"]),
        ("Et du beurre aussi.", ["milk", "eggs", "rye bread", "beurre"]),
        ("put butter on it too", ["milk", "eggs", "rye bread", "butter"]),
        ("ajoute aussi du beurre", ["milk", "eggs", "rye bread", "beurre"]),
    ],
)
def test_the_next_words_may_be_about_the_same_list(lists: OwnLists, said: str, left: list[str]) -> None:
    lists.handle("add milk, eggs and rye bread to my shopping list")

    assert lists.handle(said)

    assert items(lists) == left


FOLLOWS_NOT = """
add two minutes | add 5 minutes | take a screenshot | remove the title | delete the file | add a reminder for tomorrow |
and what's the weather | add this too | delete it | add a contact | take the train home | open Spotify too |
turn the volume down too | thanks | that's all | add butter to the recipe in Word | me too | you too | not too bad |
add oranges and open Spotify | mets un minuteur de dix minutes | ajoute deux minutes | and close the window too |
and me too | butter too | and thank you too | add a slide | ajoute une ligne
"""


@pytest.mark.parametrize("said", [one.strip() for one in FOLLOWS_NOT.replace("\n", " ").split("|")])
def test_what_is_said_after_a_list_may_be_something_else(lists: OwnLists, said: str) -> None:
    lists.handle("add milk, eggs and rye bread to my shopping list")

    assert lists.handle(said) is None

    assert items(lists) == ["milk", "eggs", "rye bread"]


def test_a_list_is_forgotten_as_the_subject_after_a_while(lists: OwnLists, monkeypatch: pytest.MonkeyPatch) -> None:
    lists.handle("add milk to my shopping list")
    later = own_lists.time.monotonic() + 60
    monkeypatch.setattr(own_lists.time, "monotonic", lambda: later)

    assert lists.handle("take the milk off") is None
    assert lists.handle("add butter") is None


def test_without_a_list_before_it_nothing_is_added(lists: OwnLists) -> None:
    assert lists.handle("add butter") is None
    assert lists.names() == []


SECRETS = """
add my passwords hunter2 and swordfish to my to-do list | start a list called password hunter2 |
add sk-proj-abcdefghijklmnopqrstuvwxyz1234567890 to my to-do list | add the passcodes 1234 to my shopping list |
add pass word hunter2 to my shopping list | add the door code 4821 to my to-do list |
ajoute le code de la carte bleue 4821 à ma liste de courses | ajoute le digicode 48B21 à ma liste de tâches |
crée une liste appelée mot de passe
"""


@pytest.mark.parametrize("said", [one.strip() for one in SECRETS.replace("\n", " ").split("|")])
def test_no_secret_is_written_down(lists: OwnLists, tmp_path: Path, said: str) -> None:
    answer = lists.handle(said)
    assert answer is not None and ("I do not keep passwords" in answer or "Je ne garde ni mots de passe" in answer)
    written = "".join(path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file())
    assert not any(secret in written for secret in ("hunter2", "sk-proj", "1234", "4821", "48B21"))


def test_things_that_only_sound_like_a_secret_are_kept(lists: OwnLists) -> None:
    for thing in ("a rolling pin", "safety pins", "a secret santa gift"):
        assert lists.handle(f"add {thing} to my shopping list") is not None
    kept = " ".join(lists.items("shopping"))
    assert "rolling pin" in kept and "safety pins" in kept and "secret santa" in kept


def test_deleting_everything_deletes_the_copies_too(tmp_path: Path) -> None:
    path = tmp_path / "lists.json"
    path.write_text('{"lists": ["ask the doctor about the biopsy"', encoding="utf-8")
    store = OwnLists(path)
    assert store.names() == []
    (tmp_path / "lists.tmp").write_text("biopsy", encoding="utf-8")
    (tmp_path / "other.damaged-1").write_text("not ours", encoding="utf-8")
    assert len(list(tmp_path.glob("lists.*"))) == 2, "the damaged file was set aside"
    store.clear()
    assert [p.name for p in tmp_path.iterdir()] == ["other.damaged-1"]


ON_THE_SCREEN = """
delete the last item from the list | add a column to the list | put a border on the list | clear the list |
delete the list | remove the duplicates from the list | supprime la dernière ligne de la liste |
take me off the list | supprime la liste | vide la liste | add a checkbox to the list | add a comment to the list |
remove item 2 from the list | add a row to the list | ajoute une ligne à la liste | add a heading to the list
"""


@pytest.mark.parametrize("said", [one.strip() for one in ON_THE_SCREEN.replace("\n", " ").split("|")])
def test_the_list_in_a_program_is_not_the_shopping_list(full: OwnLists, said: str) -> None:
    before = items(full), items(full, "to do")
    full._subject = None  # the last request about a list is long ago
    assert full.handle(said) is None
    assert (items(full), items(full, "to do")) == before


@pytest.mark.parametrize(
    "said", [one.strip() for one in OTHERS.replace("\n", " ").split("|") if "the list" not in one and "what" not in one]
)
def test_other_requests_are_left_alone_with_lists_too(full: OwnLists, said: str) -> None:
    before = items(full), items(full, "to do")
    full._subject = None
    full.handle(said)
    assert (items(full), items(full, "to do")) == before


def test_the_list_that_was_just_used_is_the_list(full: OwnLists) -> None:
    full.handle("what's on my shopping list")
    assert full.handle("remove the last item from the list") == "Off your shopping list: rye bread."
    assert (full.handle("clear the list") or "").endswith("?"), "there are two, and emptying one is not guessed"
    assert full.handle("the shopping one") is not None
    assert items(full) == [] and items(full, "to do") == ["call the Dentist"]


def test_everything_except_keeps_what_is_named(full: OwnLists) -> None:
    assert (
        full.handle("remove everything except milk from my shopping list")
        == "Off your shopping list: eggs and rye bread."
    )
    assert items(full) == ["milk"]
    full.handle("add eggs to my shopping list")
    answer = full.handle("remove everything but the caviar from my shopping list")
    assert answer == "There is no caviar on your shopping list, so I left it as it is."
    assert items(full) == ["milk", "eggs"]


def test_a_locked_file_loses_no_list(full: OwnLists, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A virus scanner or a backup may hold the file for a moment; that is no damage."""
    path, read = tmp_path / "lists.json", Path.read_text

    def locked(self: Path, *args: str, **kwargs: str) -> str:
        if self == path:
            raise PermissionError(13, "used by another process")
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    told = "I cannot open your lists right now, so nothing was changed. Try again in a moment."
    assert full.handle("add butter to my shopping list") == told
    assert full.handle("open Spotify") is None, "what is not about a list is not disturbed"
    monkeypatch.setattr(Path, "read_text", read)
    assert items(full) == ["milk", "eggs", "rye bread"]
    assert [p.name for p in tmp_path.iterdir()] == ["lists.json"]


def test_a_list_that_cannot_be_saved_is_admitted(full: OwnLists, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(self: Path, _target: Path) -> Path:
        raise PermissionError(13, "used by another process")

    monkeypatch.setattr(Path, "replace", refused)
    assert full.handle("add butter to my shopping list") == (
        "I cannot open your lists right now, so nothing was changed. Try again in a moment."
    )


def test_the_owner_hears_that_the_file_was_damaged(tmp_path: Path) -> None:
    (tmp_path / "lists.json").write_text("{ not json", encoding="utf-8")
    lists = OwnLists(tmp_path / "lists.json")
    first = lists.handle("add milk to my shopping list")
    assert first is not None and first.endswith("The file with your lists was damaged; I set it aside.")
    second = lists.handle("add eggs to my shopping list")
    assert second == "Added to your shopping list: eggs."


@pytest.mark.parametrize(
    "said",
    [
        "clear my shopping list except for the milk",
        "remove everything from my shopping list except milk",
        "enlève tout sauf le milk de ma liste de courses",
        "vide ma liste de courses sauf milk",
    ],
)
def test_other_ways_to_keep_one_thing(full: OwnLists, said: str) -> None:
    assert full.handle(said) is not None
    assert items(full) == ["milk"]
    assert full.handle("bring back my shopping list") is not None
    assert sorted(items(full)) == ["eggs", "milk", "rye bread"]


@pytest.mark.parametrize(
    ("said", "question"),
    [
        ("add something to my shopping list", "What shall I put on your shopping list?"),
        ("I want to add an item to my shopping list", "What shall I put on your shopping list?"),
        ("ajoute quelque chose à ma liste de courses", "Qu'est-ce que je mets sur ta liste de courses ?"),
    ],
)
def test_what_goes_on_the_list_is_asked_if_it_was_not_said(lists: OwnLists, said: str, question: str) -> None:
    assert lists.handle(said) == question
    assert lists.handle("bread and butter") is not None
    assert items(lists) == ["bread", "butter"]


REQUESTS = [
    "open Spotify", "what's the weather", "turn it up", "set a timer for ten minutes", "wake me up at 7",
    "remind me to call Anna at 5", "mute Discord", "find my invoice", "start Word", "read my emails",
    "text Anna I'm late", "show me the desktop", "play something by Adele", "take a screenshot", "set a timer",
    "timer for ten minutes", "how much is 12 times 12", "speak slower", "réveille-moi à 7 h",
    "mets un minuteur de dix minutes", "rappelle-moi d'appeler Anna à 17 h", "lance Word", "lis mes mails",
    "cherche ma facture", "monte le son", "coupe Discord", "combien de temps reste-t-il",
]  # fmt: skip


@pytest.mark.parametrize("said", REQUESTS)
def test_another_request_is_not_put_on_the_list(lists: OwnLists, said: str) -> None:
    lists.handle("add something to my shopping list")

    assert lists.handle(said) is None
    assert lists.handle("bread") is None, "the question is over"
    assert items(lists) == []


@pytest.mark.parametrize(
    "said",
    [
        "read back what I put on my shopping list for this week",
        "combien d'objets sont sur ma liste de courses",
        "est-ce que j'ai quelque chose sur ma liste de courses",
    ],
)
def test_more_ways_to_hear_a_list(full: OwnLists, said: str) -> None:
    assert "milk, eggs" in str(full.handle(said))


def test_a_thing_can_be_cancelled(full: OwnLists) -> None:
    assert full.handle("cancel the milk from the shopping list")
    assert items(full) == ["eggs", "rye bread"]


REFUSALS = [
    ("never mind", "Okay."), ("nothing", "Okay."), ("no", "Okay."), ("not now", "Okay."), ("later", "Okay."),
    ("I don't know", "Okay."), ("no idea", "Okay."), ("that's all", "Okay."), ("no thanks", "Okay."),
    ("plus tard", "D'accord."), ("pas maintenant", "D'accord."), ("je ne sais pas", "D'accord."),
    ("c'est tout", "D'accord."), ("laisse tomber", "D'accord."), ("non merci", "D'accord."),
]  # fmt: skip


@pytest.mark.parametrize(("said", "answer"), REFUSALS)
@pytest.mark.parametrize("asked", ["add something to my shopping list", "make a new list"])
def test_a_refusal_ends_the_question_and_is_kept_nowhere(lists: OwnLists, asked: str, said: str, answer: str) -> None:
    assert (lists.handle(asked) or "").endswith("?")

    assert lists.handle(said) == answer
    assert lists.handle("bread") is None, "the question is over"
    assert items(lists) == [] and set(lists.names()) <= {"shopping"}


@pytest.mark.parametrize("said", ["hold on", "one moment", "let me think", "attends", "une seconde"])
def test_somebody_who_needs_a_moment_can_still_answer(lists: OwnLists, said: str) -> None:
    lists.handle("add something to my shopping list")

    assert lists.handle(said) in {"Take your time.", "Prends ton temps."}
    assert lists.handle("milk") == "Added to your shopping list: milk."


@pytest.mark.parametrize("said", [*REQUESTS, "cancel my alarm"])
def test_another_request_is_no_name_for_a_list(lists: OwnLists, said: str) -> None:
    assert lists.handle("make a new list") == "What is the list called?"

    lists.handle(said)

    assert lists.names() == []


@pytest.mark.parametrize(
    ("said", "wanted"),
    [
        ("milk", ["milk"]),
        ("du lait", ["lait"]),
        ("add milk", ["milk"]),
        ("put milk and eggs on it", ["milk", "eggs"]),
        ("mets du lait", ["lait"]),
        ("ajoute des œufs", ["œufs"]),
        ("a kitchen timer", ["a kitchen timer"]),
        ("fish fingers, peas", ["fish fingers", "peas"]),
        ("a set of screwdrivers", ["a set of screwdrivers"]),
        ("1,5 litre de lait", ["1,5 litre de lait"]),
    ],
)
def test_plain_things_still_answer_the_question(lists: OwnLists, said: str, wanted: list[str]) -> None:
    lists.handle("add something to my shopping list")

    assert lists.handle(said) is not None
    assert items(lists) == wanted


@pytest.mark.parametrize("said", ["call Anna", "buy stamps", "text Anna about Friday", "find the passport"])
def test_something_to_do_answers_the_question_about_the_to_do_list(lists: OwnLists, said: str) -> None:
    lists.handle("add something to my to-do list")

    assert lists.handle(said) is not None
    assert items(lists, "to do") == [said]


@pytest.mark.parametrize("said", ["set a timer for ten minutes", "open Spotify", "mute Discord", "wake me up at 7"])
def test_what_is_for_the_computer_does_not_go_on_the_to_do_list(lists: OwnLists, said: str) -> None:
    lists.handle("add something to my to-do list")

    assert lists.handle(said) is None
    assert items(lists, "to do") == []


@pytest.mark.parametrize(
    ("said", "wanted"),
    [
        ("ajoute 1,5 litre de lait à ma liste de courses", ["1,5 litre de lait"]),
        ("add 2,5 kilos of flour, milk to my shopping list", ["2,5 kilos of flour", "milk"]),
        ("ajoute des œufs à ma liste de courses", ["œufs"]),
    ],
)
def test_a_comma_in_a_number_does_not_part_two_things(lists: OwnLists, said: str, wanted: list[str]) -> None:
    lists.handle(said)
    assert items(lists) == wanted


# --- the way back ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "clear my shopping list",
        "delete my shopping list",
        "add butter to my shopping list",
        "take the milk off my shopping list",
        "remove everything except milk from my shopping list",
        "make a packing list",
    ],
)
def test_the_last_change_of_a_list_can_be_taken_back(full: OwnLists, said: str) -> None:
    before = {name: items(full, name) for name in full.names()}
    full.handle(said)
    back = full.way_back()

    assert back is not None and {name: items(full, name) for name in full.names()} != before
    assert back() is True
    assert {name: items(full, name) for name in full.names()} == before


@pytest.mark.parametrize("said", ["what's on my shopping list", "is there milk on my shopping list", "open Spotify"])
def test_there_is_no_way_back_from_what_changed_nothing(full: OwnLists, said: str) -> None:
    full.handle("add butter to my shopping list")
    full.handle(said)
    assert full.way_back() is None


def test_a_list_that_was_changed_since_is_not_put_back(full: OwnLists) -> None:
    full.handle("clear my shopping list")
    back = full.way_back()
    full.handle("add butter to my shopping list")

    assert back is not None and back() is False
    assert items(full) == ["butter"]


@pytest.mark.parametrize(
    ("said", "wanted"),
    [
        ("I need bread", ["bread"]),
        ("we need more coffee and some sugar", ["coffee", "sugar"]),
        ("we're out of milk", ["milk"]),
        ("um, milk and, uh, eggs", ["milk", "eggs"]),
        ("yes, milk please", ["milk"]),
        ("il me faut du lait", ["lait"]),
        ("on a besoin de café", ["café"]),
        ("il n'y a plus de beurre", ["beurre"]),
        ("euh, du pain et, euh, des œufs", ["pain", "œufs"]),
        ("more bin bags", ["bin bags"]),
        ("needles", ["needles"]),
    ],
)
def test_an_answer_in_a_sentence_is_kept_as_the_thing_alone(lists: OwnLists, said: str, wanted: list[str]) -> None:
    lists.handle("add something to my shopping list")
    lists.handle(said)
    assert items(lists) == wanted


@pytest.mark.parametrize(
    ("said", "wanted"),
    [
        ("add um milk and uh eggs to my shopping list", ["milk", "eggs"]),
        ("ajoute euh du lait à ma liste de courses", ["lait"]),
        ("add Uhu glue to my shopping list", ["Uhu glue"]),
    ],
)
def test_hesitation_is_not_written_down(lists: OwnLists, said: str, wanted: list[str]) -> None:
    lists.handle(said)
    assert items(lists) == wanted


@pytest.mark.parametrize(
    "said",
    ["paint brushes", "paint for the kitchen", "tape", "tap water", "Play-Doh", "book ends", "sleep mask",
     "printer paper", "lock for the shed", "check shirts", "coupe-ongles", "colle blanche", "colle", "lis blancs"],
)  # fmt: skip
def test_a_thing_that_is_called_like_an_action_is_a_thing(lists: OwnLists, said: str) -> None:
    lists.handle("add something to my shopping list")
    lists.handle(said)
    assert items(lists) == [said]


@pytest.mark.parametrize(
    "said",
    ["paint the fish yellow", "print this page", "book a table", "set the volume to 20", "lock the computer",
     "check my email", "copy this", "turn up the sound", "type my address", "coupe le son", "colle le texte",
     "imprime la page", "lis-moi mes mails", "ouvre-le"],
)  # fmt: skip
def test_an_action_that_is_called_like_a_thing_is_no_thing(lists: OwnLists, said: str) -> None:
    lists.handle("add something to my shopping list")
    assert lists.handle(said) is None
    assert items(lists) == []
