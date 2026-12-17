"""Tests for whole documents (CR8): reading PDF, Word and text files, splitting long ones, citing pages."""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from openskydive import chat as chat_module
from openskydive import documents as documents_module
from openskydive.documents import (
    Document,
    DocumentError,
    Part,
    best_parts,
    from_address,
    from_page,
    from_title,
    labelled,
    notes_for,
    read_file,
)
from openskydive.errands import Note, Writer, may_have_parts


def pdf_with(path: Path, pages: list[str]) -> Path:
    """Write a small PDF whose pages carry these texts in a real text layer."""
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(612, 792)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})  # fmt: skip
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as out:
        writer.write(out)
    return path


def docx_with(path: Path, paragraphs: list[tuple[str, str]]) -> Path:
    """Write a minimal Word file: (style, text) per paragraph; style "Heading1" starts a section."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(
        f"<w:p>{f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ''}<w:r><w:t>{text}</w:t></w:r></w:p>"
        for style, text in paragraphs
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body>{body}</w:body></w:document>')
    return path


def test_a_word_file_with_billion_laughs_is_refused(tmp_path: Path) -> None:
    """Nested entities would unpack to gigabytes; expat stops them and the user hears that the file is damaged."""
    entities = '<!ENTITY a "lol">' + "".join(
        f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(9)
    )
    xml = f'<?xml version="1.0"?><!DOCTYPE d [{entities}]><d>&j;</d>'
    path = tmp_path / "bomb.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", xml)
    with pytest.raises(DocumentError, match="could not read"):
        read_file(path)


def test_a_word_file_that_unpacks_too_large_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents_module, "MAX_FILE", 100)
    with pytest.raises(DocumentError, match="too large"):
        read_file(docx_with(tmp_path / "big.docx", [("", "x" * 500)]))


def test_a_huge_text_file_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents_module, "MAX_FILE", 100)
    path = tmp_path / "huge.txt"
    path.write_text("word " * 100, encoding="utf-8")
    with pytest.raises(DocumentError, match="too large"):
        read_file(path)


def test_a_pdf_is_read_page_by_page(tmp_path: Path) -> None:
    document = read_file(pdf_with(tmp_path / "contract.pdf", ["Parties and scope", "The lease ends on 31 May 2027"]))
    assert document.name == "contract.pdf"
    assert [p.label for p in document.parts] == ["page 1", "page 2"]
    assert "31 May 2027" in document.parts[1].text


def test_a_pdf_without_text_is_reported_not_guessed(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    path = tmp_path / "scan.pdf"
    with path.open("wb") as out:
        writer.write(out)
    with pytest.raises(DocumentError, match="picture of text"):
        read_file(path)


def test_a_word_file_is_split_at_its_headings(tmp_path: Path) -> None:
    path = docx_with(tmp_path / "lease.docx", [("", "Between A and B."), ("Heading1", "Termination"),
                                                 ("", "Either side may end it with three months notice.")])  # fmt: skip
    document = read_file(path)
    assert [p.label for p in document.parts] == ["the beginning", "section Termination"]


@pytest.mark.parametrize("name", ["virus.exe", "sheet.xlsx"])
def test_other_files_are_not_read(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_bytes(b"x")
    with pytest.raises(DocumentError):
        read_file(tmp_path / name)


def test_the_open_file_is_found_by_address_or_title(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    docs.mkdir()
    pdf = pdf_with(docs / "my contract.pdf", ["x"])
    address = "file:///" + str(pdf).replace("\\", "/").replace(" ", "%20")
    assert from_address(address, [docs]) == pdf
    assert from_address(address, [tmp_path / "Desktop"]) is None
    assert from_address("https://example.com/a.pdf", [docs]) is None
    assert from_title("my contract.pdf - Adobe Acrobat Reader", lambda name: docs / name) == docs / "my contract.pdf"
    assert from_title("Inbox - Outlook", lambda name: docs / name) is None


def test_a_short_document_goes_in_whole_with_its_page_names() -> None:
    document = Document("a.pdf", (Part("page 1", "Hello"), Part("page 2", "The lease ends in May.")))
    notes = notes_for(document, "when does it end", 30_000, lambda label, text: "unused")
    assert len(notes) == 1 and notes[0].text == "[page 1]\nHello\n\n[page 2]\nThe lease ends in May."


def test_a_long_document_is_summarised_in_parts_and_the_best_parts_are_kept() -> None:
    parts = tuple(Part(f"page {i}", ("filler words here. " * 120) + (" termination notice period" if i == 7 else ""))
                  for i in range(1, 21))  # fmt: skip
    asked: list[str] = []
    notes = notes_for(Document("big.pdf", parts), "what is the termination notice", 6000,
                      lambda label, text: asked.append(label) or f"summary of {label}")  # fmt: skip
    assert len(asked) > 1 and asked[0].startswith("page 1 to page ")
    assert notes[0].text.startswith("[page 1 to page ") and "summary of page 1" in notes[0].text
    assert "[page 7]" in notes[1].text
    assert all(len(note.prompt(6000)) <= 6100 for note in notes)


def test_long_lines_are_broken_so_that_nothing_is_cut() -> None:
    text = labelled([Part("page 1", "A sentence. " * 100)])
    assert all(len(line) <= 400 for line in text.splitlines())
    assert text.count("A sentence.") == 100


def test_a_long_web_page_becomes_parts() -> None:
    document = from_page("News", "\n".join(f"Paragraph {i} " + "word " * 300 for i in range(40)))
    assert len(document.parts) > 3 and document.parts[0].label == "part 1"


def test_the_best_parts_share_words_with_the_question() -> None:
    document = Document("d", (Part("page 1", "rent payment"), Part("page 2", "pets allowed"), Part("page 3", "noise")))
    assert [p.label for p in best_parts(document, "are pets allowed")] == ["page 2"]


def test_answers_from_documents_name_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def fake(client: httpx.Client, body: dict[str, Any], check: Any = None) -> str:
        sent.append(body)
        return "It ends on 31 May 2027 (page 2)."

    monkeypatch.setattr(chat_module, "chat", fake)
    writer = Writer(httpx.Client(base_url="http://127.0.0.1:1"))
    writer.answer("when does the lease end", [Note("a.pdf", "[page 2]\nThe lease ends on 31 May 2027.")])
    assert "(page 4)" in sent[-1]["messages"][0]["content"]
    writer.answer("what is the news", [Note("Google News", "Headline")])
    assert "(page 4)" not in sent[-1]["messages"][0]["content"]


@pytest.mark.parametrize("said", ["When does the contract that is open end?", "summarize this PDF in five points",
                                  "what does this document say about pets"])  # fmt: skip
def test_questions_about_an_open_document_are_split(said: str) -> None:
    assert may_have_parts(said)
