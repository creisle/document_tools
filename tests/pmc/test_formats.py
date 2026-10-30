from __future__ import annotations

from unittest.mock import Mock

from document_tools.clients import pmc


def _document(
    *,
    pmcid: str = "PMC1",
    xml: str = "<article>content</article>",
    md: str | None = None,
    text: str | None = None,
) -> dict:
    return {
        "id": 1,
        "pmcid": pmcid,
        "version": None,
        "is_historical_ocr": False,
        "is_manuscript": False,
        "is_pmc_openaccess": True,
        "license_code": None,
        "xml": xml,
        "md": md,
        "text": text,
        "last_updated_at": "2025-01-01",
    }


def test_populate_derived_formats_converts_missing_markdown_and_text(monkeypatch):
    documents = [
        _document(pmcid="PMC1", xml="<article>one</article>"),
        _document(
            pmcid="PMC2", xml="<article>two</article>", md="existing md", text="existing text"
        ),
    ]

    calls = []

    def fake_convert_format(input_format, output_format, content, source_type):
        calls.append((input_format, output_format, content, source_type))
        return f"{output_format}:{content}"

    written = []

    monkeypatch.setattr(pmc, "convert_format", fake_convert_format)
    monkeypatch.setattr(pmc, "add_documents_to_db", lambda conn, docs: written.extend(docs))

    result = pmc._populate_derived_formats(Mock(), documents)

    assert result is documents

    assert calls == [
        ("xml", "md", "<article>one</article>", "pmc"),
        ("xml", "txt", "<article>one</article>", "pmc"),
    ]

    assert documents[0]["md"] == "md:<article>one</article>"
    assert documents[0]["text"] == "txt:<article>one</article>"

    assert documents[1]["md"] == "existing md"
    assert documents[1]["text"] == "existing text"

    assert len(written) == 1
    assert written[0]["pmcid"] == "PMC1"
    assert written[0]["md"] == "md:<article>one</article>"
    assert written[0]["text"] == "txt:<article>one</article>"


def test_populate_derived_formats_only_generates_missing_text(monkeypatch):
    documents = [_document(md="existing md", text=None)]

    calls = []

    def fake_convert_format(input_format, output_format, content, source_type):
        calls.append(output_format)
        return "generated text"

    written = []

    monkeypatch.setattr(pmc, "convert_format", fake_convert_format)
    monkeypatch.setattr(pmc, "add_documents_to_db", lambda conn, docs: written.extend(docs))

    pmc._populate_derived_formats(Mock(), documents)

    assert calls == ["txt"]

    assert documents[0]["md"] == "existing md"
    assert documents[0]["text"] == "generated text"

    assert len(written) == 1
    assert written[0]["md"] == "existing md"
    assert written[0]["text"] == "generated text"


def test_populate_derived_formats_only_generates_missing_markdown(monkeypatch):
    documents = [_document(md=None, text="existing text")]

    calls = []

    def fake_convert_format(input_format, output_format, content, source_type):
        calls.append(output_format)
        return "generated markdown"

    written = []

    monkeypatch.setattr(pmc, "convert_format", fake_convert_format)
    monkeypatch.setattr(pmc, "add_documents_to_db", lambda conn, docs: written.extend(docs))

    pmc._populate_derived_formats(Mock(), documents)

    assert calls == ["md"]

    assert documents[0]["md"] == "generated markdown"
    assert documents[0]["text"] == "existing text"

    assert len(written) == 1
    assert written[0]["md"] == "generated markdown"
    assert written[0]["text"] == "existing text"


def test_populate_derived_formats_does_nothing_when_both_exist(monkeypatch):
    documents = [_document(md="existing md", text="existing text")]

    convert = Mock()
    write = Mock()

    monkeypatch.setattr(pmc, "convert_format", convert)
    monkeypatch.setattr(pmc, "add_documents_to_db", write)

    result = pmc._populate_derived_formats(Mock(), documents)

    assert result is documents
    convert.assert_not_called()
    write.assert_not_called()
