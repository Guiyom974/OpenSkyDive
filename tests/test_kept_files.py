"""Tests for the small files the owner would miss: a file that is held for a moment is not a broken one."""

from __future__ import annotations

from pathlib import Path

import pytest

from openskydive import kept_files


def _held(times: int, real: object) -> object:
    """Return a stand-in that fails ``times`` times and then does the real work."""
    left = [times]

    def work(self: Path, *args: object, **kwargs: object) -> object:
        if left[0]:
            left[0] -= 1
            raise PermissionError(13, "used by another process")
        return real(self, *args, **kwargs)  # type: ignore[operator]  # the real method of Path

    return work


def test_what_is_written_can_be_read_and_leaves_nothing_beside(tmp_path: Path) -> None:
    path = tmp_path / "new" / "things.json"
    kept_files.write(path, "café\n")
    kept_files.write(path, "thé\n")
    assert kept_files.read(path) == "thé\n"
    assert [p.name for p in path.parent.iterdir()] == ["things.json"]


def test_a_file_that_is_held_for_a_moment_is_read_and_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "things.json"
    kept_files.write(path, "old")
    monkeypatch.setattr(Path, "read_text", _held(2, Path.read_text))
    assert kept_files.read(path) == "old"
    monkeypatch.setattr(Path, "replace", _held(2, Path.replace))
    kept_files.write(path, "new")
    assert kept_files.read(path) == "new"


def test_a_file_that_stays_held_keeps_its_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "things.json"
    kept_files.write(path, "old")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", _held(99, Path.replace))
        with pytest.raises(PermissionError):
            kept_files.write(path, "new")
    assert kept_files.read(path) == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["things.json"]


def test_a_missing_file_is_said_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kept_files.time, "sleep", lambda _s: pytest.fail("there is nothing to wait for"))
    with pytest.raises(FileNotFoundError):
        kept_files.read(tmp_path / "none.json")


def test_a_broken_file_is_kept_until_everything_is_deleted(tmp_path: Path) -> None:
    path, other = tmp_path / "things.json", tmp_path / "other.damaged-1"
    path.write_text("{ broken", encoding="utf-8")
    other.write_text("not ours", encoding="utf-8")
    kept_files.set_aside(path)
    (aside,) = tmp_path.glob("things.damaged-*")
    assert aside.read_text(encoding="utf-8") == "{ broken" and not path.exists()
    kept_files.write(path, "new")
    kept_files.delete_with_copies(path)
    assert [p.name for p in tmp_path.iterdir()] == ["other.damaged-1"]
