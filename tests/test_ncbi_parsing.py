from __future__ import annotations

from document_tools.parsers.pubmed import _normalize_pubmed_metadata


def test_normalize_pubmed_metadata_maps_article_ids_and_fields():
    raw = [
        {
            "uid": "123",
            "source": "Example Journal",
            "pubtype": ["Journal Article", "Review"],
            "title": "Example title",
            "pubdate": "2026 Oct",
            "articleids": [
                {"idtype": "pubmed", "value": "123"},
                {"idtype": "pmc", "value": "PMC999"},
                {"idtype": "doi", "value": "10.1000/example"},
            ],
        }
    ]

    df = _normalize_pubmed_metadata(raw)

    assert df.to_dict("records") == [
        {
            "doi": "10.1000/example",
            "pmcid": "PMC999",
            "pmid": "123",
            "journal": "Example Journal",
            "pubtype": "Journal Article;Review",
            "title": "Example title",
            "pubdate": "2026 Oct",
        }
    ]


def test_normalize_pubmed_metadata_empty_input_has_expected_columns():
    df = _normalize_pubmed_metadata([])
    assert list(df.columns) == ["pmid", "doi", "journal", "pmcid", "pubdate", "pubtype", "title"]
    assert df.empty
