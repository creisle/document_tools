# ruff: noqa: S105, S106 -- deliberately fake token in forwarding test
import json
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from document_tools import articles


def metadata(pmid="1", doi="10.1000/a", pmcid="PMC1"):
    return {
        "pmid": pmid,
        "doi": doi,
        "pmcid": pmcid,
        "id": 999,
        "last_updated_at": "metadata-date",
        "title": "Title",
        "journal": "Journal",
    }


def pubmed_row(pmid="1", text="PubMed abstract", xml=None):
    if xml is None:
        xml = "<PubmedArticle><Abstract><AbstractText>Actual abstract</AbstractText></Abstract></PubmedArticle>"
    return {
        "id": 7,
        "pmid": pmid,
        "xml": xml,
        "text": text,
        "md": text,
        "last_updated_at": "document-date",
    }


def crossref_row(doi="10.1000/a", text="Crossref abstract"):
    return {
        "id": 8,
        "doi": doi,
        "text": text,
        "md": text,
        "xml": "<jats:p>Abstract</jats:p>",
        "title": "Crossref title",
        "source": "crossref",
        "pmid": None,
        "pmcid": None,
    }


@pytest.fixture
def services(monkeypatch):
    monkeypatch.setattr(articles.pmc, "load_documents_from_api", Mock(return_value=[]))
    meta = Mock(return_value=[metadata()])
    mapping = Mock(return_value={"10.1000/a": ["1"]})
    reverse = Mock(return_value={"1": "10.1000/a"})
    load = Mock()
    read = Mock(return_value=[pubmed_row()])
    convert = Mock(side_effect=lambda conn, rows: rows)
    crossref = Mock(return_value=pd.DataFrame([crossref_row()]))
    monkeypatch.setattr(articles, "get_metadata", meta)
    monkeypatch.setattr(articles, "_dois_to_pmids", mapping)
    monkeypatch.setattr(articles, "_pmids_to_dois", reverse)
    monkeypatch.setattr(articles.pubmed_abstracts, "load_abstracts_from_api", load)
    monkeypatch.setattr(articles.pubmed_abstracts, "get_abstracts_from_db", read)
    monkeypatch.setattr(articles.pubmed_abstracts, "_populate_formats", convert)
    monkeypatch.setattr(articles, "_get_crossref_abstracts", crossref)
    return {
        "metadata": meta,
        "mapping": mapping,
        "reverse": reverse,
        "load": load,
        "read": read,
        "convert": convert,
        "crossref": crossref,
    }


def test_pubmed_precedence_skips_crossref(services):
    conn = Mock()
    result = articles.get_abstracts(["1"], conn, strict=True)
    assert result.iloc[0]["source"] == "pubmed"
    assert result.iloc[0]["text"] == "PubMed abstract"
    assert result.iloc[0]["id"] == 7
    assert result.iloc[0]["last_updated_at"] == "document-date"
    services["crossref"].assert_not_called()
    services["reverse"].assert_not_called()
    conn.close.assert_not_called()


def test_doi_resolves_pmid_and_prefers_pubmed(services):
    result = articles.get_abstracts(["https://doi.org/10.1000/A"], Mock())
    assert result.iloc[0]["pmid"] == "1"
    assert result.iloc[0]["doi"] == "10.1000/a"
    assert result.iloc[0]["requested_id"] == "https://doi.org/10.1000/A"
    services["mapping"].assert_called_once()
    services["crossref"].assert_not_called()


def test_pmcid_resolves_pmid_without_pubmed_ordering_error(services):
    result = articles.get_abstracts(["PMC1"], Mock())
    assert result.iloc[0]["pmid"] == "1"
    assert result.iloc[0]["pmcid"] == "PMC1"
    assert result.iloc[0]["source"] == "pubmed"
    services["load"].assert_called_once()
    assert services["load"].call_args.args[1] == ["1"]


def test_crossref_only_doi_has_nullable_ncbi_ids(services):
    services["mapping"].return_value = {"10.1000/a": []}
    result = articles.get_abstracts(["10.1000/a"], Mock(), strict=True)
    assert result.iloc[0]["source"] == "crossref"
    assert result.iloc[0]["pmid"] is None
    assert result.iloc[0]["pmcid"] is None
    services["load"].assert_not_called()
    services["metadata"].assert_not_called()


def test_missing_pubmed_abstract_falls_back_with_linked_ids(services):
    services["read"].return_value = []
    result = articles.get_abstracts(["1"], Mock(), strict=True)
    assert result.iloc[0]["source"] == "crossref"
    assert result.iloc[0]["pmid"] == "1"
    assert result.iloc[0]["pmcid"] == "PMC1"
    services["crossref"].assert_called_once()
    assert services["metadata"].call_args.kwargs["strict"] is False
    assert services["crossref"].call_args.kwargs["strict"] is False


def test_title_only_pubmed_record_is_not_usable_abstract(services):
    services["read"].return_value = [
        pubmed_row(
            xml="<PubmedArticle><ArticleTitle>Only a title</ArticleTitle></PubmedArticle>",
            text="Only a title",
        )
    ]
    result = articles.get_abstracts(["1"], Mock())
    assert result.iloc[0]["source"] == "crossref"
    assert services["convert"].call_args.args[1] == []


@pytest.mark.parametrize("text", ["", "  ", None])
def test_empty_converted_pubmed_abstract_triggers_fallback(services, text):
    services["read"].return_value = [pubmed_row(text=text)]
    result = articles.get_abstracts(["1"], Mock())
    assert result.iloc[0]["source"] == "crossref"


def test_missing_doi_metadata_resolves_only_when_needed(services):
    services["metadata"].return_value = [metadata(doi=None)]
    services["read"].return_value = []
    result = articles.get_abstracts(["1"], Mock())
    services["reverse"].assert_called_once()
    assert result.iloc[0]["doi"] == "10.1000/a"


def test_pubmed_can_be_retrieved_without_metadata(services):
    services["metadata"].return_value = []
    result = articles.get_abstracts(["1"], Mock(), strict=True)
    assert result.iloc[0]["source"] == "pubmed"
    assert result.iloc[0]["title"] is None


def test_pmc_only_metadata_can_fall_back_by_doi(services):
    services["metadata"].return_value = [metadata(pmid="PMC1")]
    result = articles.get_abstracts(["PMC1"], Mock(), strict=True)
    assert result.iloc[0]["source"] == "crossref"
    assert result.iloc[0]["pmid"] is None
    assert result.iloc[0]["pmcid"] == "PMC1"
    services["load"].assert_not_called()


def test_mixed_inputs_preserve_order_and_duplicate_aliases(services):
    services["mapping"].return_value = {"10.1000/a": []}
    services["metadata"].return_value = [metadata("2", "10.1000/b", "PMC2")]
    services["read"].return_value = [pubmed_row("2")]
    inputs = ["10.1000/a", "PMC2", "2", "https://doi.org/10.1000/A"]
    result = articles.get_abstracts(inputs, Mock())
    assert result["requested_id"].tolist() == inputs
    assert result["source"].tolist() == ["crossref", "pubmed", "pubmed", "crossref"]
    services["mapping"].assert_called_once()
    assert services["crossref"].call_args.args[0] == ["10.1000/a"]
    assert services["load"].call_args.args[1] == ["2"]


def test_doi_multiple_usable_pmids_are_preserved(services):
    services["mapping"].return_value = {"10.1000/a": ["1", "2"]}
    services["metadata"].return_value = [metadata("1"), metadata("2")]
    services["read"].return_value = [pubmed_row("1"), pubmed_row("2")]
    result = articles.get_abstracts(["10.1000/a"], Mock())
    assert result["pmid"].tolist() == ["1", "2"]
    services["crossref"].assert_not_called()


def test_ambiguous_pmid_mapping_is_not_assigned_to_crossref(services):
    services["mapping"].return_value = {"10.1000/a": ["1", "2"]}
    services["read"].return_value = []
    result = articles.get_abstracts(["10.1000/a"], Mock())
    assert result.iloc[0]["pmid"] is None
    assert result.iloc[0]["pmcid"] is None


@pytest.mark.parametrize("strict", [False, True])
def test_missing_after_both_sources(services, strict):
    services["read"].return_value = []
    services["crossref"].return_value = pd.DataFrame()
    if strict:
        with pytest.raises(ValueError, match="after PubMed, PMC and Crossref"):
            articles.get_abstracts(["1"], Mock(), strict=True)
    else:
        result = articles.get_abstracts(["1"], Mock())
        assert result.empty
        assert list(result.columns) == articles.ABSTRACT_COLUMNS


def test_no_doi_cannot_fall_back(services):
    services["metadata"].return_value = [metadata(doi=None)]
    services["reverse"].return_value = {"1": None}
    services["read"].return_value = []
    assert articles.get_abstracts(["1"], Mock()).empty
    services["crossref"].assert_not_called()


def test_crossref_empty_converted_content_is_missing(services):
    services["read"].return_value = []
    services["crossref"].return_value = pd.DataFrame([crossref_row(text="")])
    with pytest.raises(ValueError, match="unavailable"):
        articles.get_abstracts(["1"], Mock(), strict=True)


def test_crossref_options_are_forwarded(services):
    services["read"].return_value = []
    session = Mock()
    articles.get_abstracts(
        ["1"], Mock(), crossref_session=session, mailto="user@example.org", api_token="test-token"
    )
    assert services["crossref"].call_args.kwargs["session"] is session
    assert services["crossref"].call_args.kwargs["mailto"] == "user@example.org"
    assert services["crossref"].call_args.kwargs["api_token"] == "test-token"


def test_network_error_is_not_treated_as_missing(services):
    services["load"].side_effect = requests.HTTPError("503")
    with pytest.raises(requests.HTTPError):
        articles.get_abstracts(["1"], Mock())
    services["crossref"].assert_not_called()


def test_owned_connection_initializes_tables_and_closes(services, monkeypatch):
    conn = Mock()
    monkeypatch.setattr(articles, "connect", lambda: conn)
    articles.get_abstracts(["1"])
    sql = "\n".join(call.args[0] for call in conn.execute.call_args_list)
    assert "CREATE TABLE IF NOT EXISTS article_metadata" in sql
    assert "CREATE TABLE IF NOT EXISTS pubmed_abstracts" in sql
    assert "CREATE TABLE IF NOT EXISTS crossref_abstracts" in sql
    conn.close.assert_called_once_with()


def test_owned_connection_closes_on_strict_failure(services, monkeypatch):
    conn = Mock()
    monkeypatch.setattr(articles, "connect", lambda: conn)
    services["read"].return_value = []
    services["crossref"].return_value = pd.DataFrame()
    with pytest.raises(ValueError):
        articles.get_abstracts(["1"], strict=True)
    conn.close.assert_called_once_with()


def test_empty_input_never_connects(monkeypatch):
    connect = Mock()
    monkeypatch.setattr(articles, "connect", connect)
    result = articles.get_abstracts([])
    assert result.empty
    assert list(result.columns) == articles.ABSTRACT_COLUMNS
    connect.assert_not_called()


@pytest.mark.parametrize("identifier", ["", " ", None, 123, "invalid", "PMCabc"])
def test_invalid_identifiers_fail_before_connecting(identifier, monkeypatch):
    connect = Mock()
    monkeypatch.setattr(articles, "connect", connect)
    with pytest.raises(ValueError):
        articles.get_abstracts([identifier])
    connect.assert_not_called()


@pytest.mark.parametrize(
    ("xml", "expected"),
    [
        (
            "<PubmedArticle><Abstract><AbstractText> </AbstractText></Abstract></PubmedArticle>",
            False,
        ),
        (
            "<PubmedArticle><Abstract><AbstractText><i>nested</i> text</AbstractText></Abstract></PubmedArticle>",
            True,
        ),
        (
            "<PubmedArticle><OtherAbstract><AbstractText>Alternative abstract</AbstractText></OtherAbstract></PubmedArticle>",
            True,
        ),
    ],
)
def test_pubmed_abstract_detection(xml, expected):
    assert articles._has_pubmed_abstract({"xml": xml}) is expected


def pmc_document(xml=None, **kwargs):
    return {
        "id": 10,
        "pmcid": "PMC1",
        "last_updated_at": "pmc-date",
        "is_manuscript": False,
        "is_historical_ocr": False,
        "xml": xml
        or "<article><front><article-meta><abstract><p>PMC abstract</p></abstract></article-meta></front><body><p>FULL TEXT BODY</p></body><back><p>REFERENCES</p></back></article>",
        **kwargs,
    }


def test_pmcid_uses_pubmed_before_fetching_pmc(services):
    articles.get_abstracts(["PMC1"], Mock())
    articles.pmc.load_documents_from_api.assert_not_called()
    services["crossref"].assert_not_called()


def test_pmcid_without_pmid_uses_pmc_abstract_before_crossref(services, monkeypatch):
    services["metadata"].return_value = [metadata(pmid="PMC1")]
    document = pmc_document()
    articles.pmc.load_documents_from_api.return_value = [document]
    convert = Mock(side_effect=["PMC abstract", "PMC abstract"])
    monkeypatch.setattr(articles, "convert_format", convert)
    result = articles.get_abstracts(["PMC1"], Mock(), strict=True)
    assert result.iloc[0]["source"] == "pmc"
    assert result.iloc[0]["pmid"] is None
    assert result.iloc[0]["pmcid"] == "PMC1"
    assert result.iloc[0]["id"] == 10
    assert "FULL TEXT BODY" not in result.iloc[0]["xml"]
    assert "REFERENCES" not in result.iloc[0]["xml"]
    assert "PMC abstract" in result.iloc[0]["xml"]
    assert "FULL TEXT BODY" in document["xml"]  # Cached full text was not mutated.
    services["load"].assert_not_called()
    services["crossref"].assert_not_called()
    assert all(call.kwargs["source_type"] == "pmc" for call in convert.call_args_list)


def test_pmcid_with_missing_pubmed_abstract_uses_pmc_fallback(services, monkeypatch):
    services["read"].return_value = []
    articles.pmc.load_documents_from_api.return_value = [pmc_document()]
    monkeypatch.setattr(articles, "convert_format", Mock(return_value="PMC abstract"))
    result = articles.get_abstracts(["PMC1"], Mock(), strict=True)
    assert result.iloc[0]["source"] == "pmc"
    assert result.iloc[0]["pmid"] == "1"
    services["crossref"].assert_not_called()


def test_pmc_without_abstract_falls_through_to_crossref(services):
    services["read"].return_value = []
    articles.pmc.load_documents_from_api.return_value = [
        pmc_document(xml="<article><body><p>Full text only</p></body></article>")
    ]
    result = articles.get_abstracts(["PMC1"], Mock())
    assert result.iloc[0]["source"] == "crossref"


def test_pmid_does_not_trigger_extra_pmc_fulltext_fetch(services):
    services["read"].return_value = []
    articles.get_abstracts(["1"], Mock())
    articles.pmc.load_documents_from_api.assert_not_called()


def test_pmc_fallback_prefers_publisher_xml(services, monkeypatch):
    services["metadata"].return_value = [metadata(pmid="PMC1")]
    articles.pmc.load_documents_from_api.return_value = [
        pmc_document(id=11, is_manuscript=True),
        pmc_document(id=12, is_historical_ocr=True),
        pmc_document(id=13),
    ]
    monkeypatch.setattr(articles, "convert_format", Mock(return_value="PMC abstract"))
    result = articles.get_abstracts(["PMC1"], Mock())
    assert result.iloc[0]["id"] == 13


def test_pmc_abstract_with_namespace(monkeypatch):
    document = pmc_document(
        xml='<article xmlns="urn:jats"><front><article-meta><abstract><p>Text</p></abstract></article-meta></front><body>BODY</body></article>'
    )
    monkeypatch.setattr(articles, "convert_format", Mock(return_value="Text"))
    row = articles._pmc_abstract(document)
    assert row["text"] == "Text"
    assert "BODY" not in row["xml"]


@pytest.mark.parametrize(
    "xml",
    [
        "<article><front><article-meta><abstract> </abstract></article-meta></front><body>BODY</body></article>",
        '<article><front><article-meta><abstract abstract-type="graphical">Graphical caption</abstract></article-meta></front></article>',
        "<article><body><sub-article><front><article-meta><abstract>Other article</abstract></article-meta></front></sub-article></body></article>",
    ],
)
def test_pmc_fulltext_or_graphical_content_is_not_an_abstract(xml):
    assert articles._pmc_abstract(pmc_document(xml=xml)) is None


def test_many_doi_inputs_resolved_in_one_call_with_pubmed_precedence(services):
    conn = Mock()
    inputs = ["10.1000/a", "10.1000/b", "https://doi.org/10.1000/A"]
    services["mapping"].return_value = {"10.1000/a": ["1"], "10.1000/b": ["2"]}
    services["metadata"].return_value = [metadata("1", "10.1000/a"), metadata("2", "10.1000/b")]
    services["read"].return_value = [pubmed_row("1"), pubmed_row("2")]
    frame = articles.get_abstracts(inputs, conn)
    services["mapping"].assert_called_once_with(
        ["10.1000/a", "10.1000/b"], conn, expiry_days=7, force_refresh=False
    )
    assert frame["requested_id"].tolist() == inputs
    assert frame["pmid"].tolist() == ["1", "2", "1"]
    assert frame["source"].tolist() == ["pubmed"] * 3
    services["crossref"].assert_not_called()


def test_missing_dois_for_many_pmids_resolved_in_one_call(services):
    conn = Mock()
    services["metadata"].return_value = [metadata("1", doi=None), metadata("2", doi=None)]
    services["read"].return_value = []
    services["reverse"].return_value = {"1": "10.1000/a", "2": "10.1000/b"}
    services["crossref"].return_value = pd.DataFrame(
        [crossref_row("10.1000/a"), crossref_row("10.1000/b")]
    )
    frame = articles.get_abstracts(["1", "2"], conn)
    services["reverse"].assert_called_once_with(["1", "2"], conn)
    assert frame["doi"].tolist() == ["10.1000/a", "10.1000/b"]
    assert frame["source"].tolist() == ["crossref", "crossref"]


def test_unified_abstract_retrieval_forwards_miss_cache_options(services):
    conn = Mock()
    articles.get_abstracts(
        ["10.1000/a"], conn, pubmed_miss_expiry_days=2, refresh_pubmed_misses=True
    )
    services["mapping"].assert_called_once_with(
        ["10.1000/a"], conn, expiry_days=2, force_refresh=True
    )


def dated_crossref_row():
    row = crossref_row()
    row["json_data"] = json.dumps(
        {
            "published-print": {"date-parts": [[2020, 6, 1]]},
            "published-online": {"date-parts": [[2019, 12, 31]]},
        }
    )
    return row


@pytest.mark.parametrize("requested", ["10.1000/a", "https://doi.org/10.1000/A", "doi:10.1000/a"])
@pytest.mark.parametrize(
    "cutoff,included", [("2019-12-30", False), ("2019-12-31", True), ("2020-01-01", True)]
)
def test_doi_only_crossref_cutoff_without_pmid_or_pmcid(services, requested, cutoff, included):
    services["mapping"].return_value = {"10.1000/a": []}
    services["crossref"].return_value = pd.DataFrame([dated_crossref_row()])
    result = articles.get_abstracts([requested], Mock(), strict=True, cutoff_date=cutoff)
    assert result.requested_id.tolist() == ([requested] if included else [])
    if included:
        assert result.iloc[0].pmid is None and result.iloc[0].pmcid is None
        assert result.iloc[0].pubdate_search == date(2019, 12, 31)
    services["load"].assert_not_called()


@pytest.mark.parametrize("cutoff,included", [("2019-12-31", False), ("2020-01-01", True)])
def test_shared_cutoff_applies_to_pubmed(services, cutoff, included):
    services["metadata"].return_value[0]["pubdate_search"] = date(2020, 1, 1)
    result = articles.get_abstracts(["1"], Mock(), strict=True, cutoff_date=cutoff)
    assert result.pmid.tolist() == (["1"] if included else [])


def test_cutoff_does_not_turn_filtered_doi_aliases_into_missing_inputs(services):
    services["mapping"].return_value = {"10.1000/a": []}
    services["crossref"].return_value = pd.DataFrame([dated_crossref_row()])
    result = articles.get_abstracts(
        ["10.1000/a", "https://doi.org/10.1000/A"], Mock(), strict=True, cutoff_date="2019-12-31"
    )
    assert result.requested_id.tolist() == ["10.1000/a", "https://doi.org/10.1000/A"]


def test_shared_cutoff_requires_known_pubmed_search_date(services):
    with pytest.raises(ValueError, match="pubdate_search"):
        articles.get_abstracts(["1"], Mock(), cutoff_date="2020-01-01")


@pytest.mark.parametrize("cutoff", ["2020", "2020/01/01", "2020-02-30"])
def test_shared_invalid_cutoff_fails_before_retrieval(services, cutoff):
    with pytest.raises(ValueError):
        articles.get_abstracts(["10.1000/a"], Mock(), cutoff_date=cutoff)
    services["mapping"].assert_not_called()
    services["load"].assert_not_called()


@pytest.mark.parametrize("cutoff,included", [("2019-12-31", False), ("2020-01-01", True)])
def test_shared_cutoff_applies_to_pmc_only_articles(services, monkeypatch, cutoff, included):
    row = metadata(pmid="")
    row["pubdate_search"] = date(2020, 1, 1)
    services["metadata"].return_value = [row]
    monkeypatch.setattr(
        articles.pmc, "load_documents_from_api", Mock(return_value=[{"pmcid": "PMC1"}])
    )
    monkeypatch.setattr(
        articles,
        "_pmc_abstract",
        Mock(
            return_value={
                "pmcid": "PMC1",
                "source": "pmc",
                "text": "PMC abstract",
                "md": "PMC abstract",
            }
        ),
    )
    result = articles.get_abstracts(["PMC1"], Mock(), strict=True, cutoff_date=cutoff)
    assert result.pmcid.tolist() == (["PMC1"] if included else [])
    services["crossref"].assert_not_called()


def test_doi_only_cutoff_with_actual_crossref_retrieval_function(services, monkeypatch):
    services["mapping"].return_value = {"10.1000/a": []}
    monkeypatch.setattr(
        articles, "_get_crossref_abstracts", articles.crossref_abstracts.get_abstracts
    )
    monkeypatch.setattr(articles.crossref_abstracts, "load_abstracts_from_api", Mock())
    monkeypatch.setattr(
        articles.crossref_abstracts,
        "get_abstracts_from_db",
        Mock(return_value=[dated_crossref_row()]),
    )
    result = articles.get_abstracts(["10.1000/a"], Mock(), cutoff_date="2019-12-31")
    assert result.doi.tolist() == ["10.1000/a"]
    assert result.iloc[0].source == "crossref"
    assert result.iloc[0].pubdate_search == date(2019, 12, 31)
