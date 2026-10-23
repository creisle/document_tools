"""High-level article retrieval with PubMed-first abstract fallback."""

import re
from copy import deepcopy
from typing import TYPE_CHECKING
from xml.etree import ElementTree

import pandas as pd
from biomed_article_converter import convert_format

from .clients import crossref_abstracts, pmc, pubmed_abstracts
from .clients.crossref_abstracts import get_abstracts as _get_crossref_abstracts
from .clients.pmc import get_documents
from .clients.pubmed_dates import parse_cutoff_date
from .clients.pubmed_metadata import create_db_table as create_metadata_table
from .clients.pubmed_metadata import get_metadata
from .db import connect
from .identifiers import dois_to_pmids as _dois_to_pmids
from .identifiers import normalize_doi as _normalize_doi
from .identifiers import pmids_to_dois as _pmids_to_dois
from .types import DbConnection

if TYPE_CHECKING:
    import requests_cache

ABSTRACT_COLUMNS = [
    "id",
    "pmid",
    "pmcid",
    "doi",
    "title",
    "journal",
    "pubdate",
    "pubdate_search",
    "pubtype",
    "xml",
    "md",
    "text",
    "last_updated_at",
    "source",
    "requested_id",
    "json_data",
]

__all__ = ["get_abstracts", "get_documents", "get_metadata"]


def _identifier(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Article identifiers must be nonempty strings")
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return "pmid", value
    if re.fullmatch(r"PMC[0-9]+", value, re.IGNORECASE):
        return "pmcid", value.upper()
    return "doi", _normalize_doi(value)


def _doi(value: str | None) -> str | None:
    try:
        return _normalize_doi(value)
    except ValueError:
        return None


def _has_pubmed_abstract(row: dict) -> bool:
    """A citation/title-only PubMed record is not an abstract."""
    xml = row.get("xml")
    if not isinstance(xml, str) or not xml.strip():
        return False
    root = ElementTree.fromstring(xml)  # noqa: S314 -- trusted cached NCBI XML
    return any(
        element.tag.rsplit("}", 1)[-1] == "AbstractText" and "".join(element.itertext()).strip()
        for element in root.iter()
    )


def _usable(row: dict) -> bool:
    return any(isinstance(row.get(key), str) and row[key].strip() for key in ("text", "md"))


def _pmc_abstract(document: dict) -> dict | None:
    """Extract front-matter abstracts without returning or overwriting full text."""
    xml = document.get("xml")
    if not isinstance(xml, str) or not xml.strip():
        return None
    root = ElementTree.fromstring(xml)  # noqa: S314 -- trusted cached PMC XML
    front = next((child for child in root if child.tag.rsplit("}", 1)[-1] == "front"), None)
    if front is None:
        return None
    meta = next((child for child in front if child.tag.rsplit("}", 1)[-1] == "article-meta"), None)
    if meta is None:
        return None
    abstracts = [
        child
        for child in meta
        if child.tag.rsplit("}", 1)[-1] == "abstract"
        and child.get("abstract-type") not in {"graphical", "toc"}
        and "".join(child.itertext()).strip()
    ]
    if not abstracts:
        return None
    # Keep the JATS article/front/article-meta structure required by the PMC parser.
    article = ElementTree.Element(root.tag, root.attrib)
    abstract_front = ElementTree.SubElement(article, front.tag, front.attrib)
    abstract_meta = ElementTree.SubElement(abstract_front, meta.tag, meta.attrib)
    for child in meta:
        if child in abstracts or child.tag.rsplit("}", 1)[-1] in {
            "article-id",
            "title-group",
            "pub-date",
        }:
            abstract_meta.append(deepcopy(child))
    abstract_xml = ElementTree.tostring(article, encoding="unicode")
    row = {
        "id": document.get("id"),
        "last_updated_at": document.get("last_updated_at"),
        "pmcid": document["pmcid"],
        "xml": abstract_xml,
        "source": "pmc",
        "text": convert_format("xml", "txt", abstract_xml, source_type="pmc"),
        "md": convert_format("xml", "md", abstract_xml, source_type="pmc"),
    }
    return row if _usable(row) else None


def get_abstracts(
    ids: list[str],
    conn: DbConnection | None = None,
    strict: bool = False,
    cutoff_date: str | None = None,
    *,
    crossref_session: "requests_cache.CachedSession | None" = None,
    mailto: str | None = None,
    api_token: str | None = None,
    pubmed_miss_expiry_days: int = 7,
    refresh_pubmed_misses: bool = False,
) -> pd.DataFrame:
    """Retrieve PMID/PMCID/DOI abstracts, preferring PubMed then Crossref.

    Return rows in input order, with the original ``requested_id`` and source.
    Repeated inputs/aliases retain separate rows. A DOI with several usable
    PubMed matches returns each verified match. Crossref-only articles have
    nullable PMID/PMCID; ambiguous DOI mappings are not assigned one PMID.
    For PMCID inputs, extract a PMC abstract only when PubMed is unavailable,
    before attempting Crossref. Strict mode raises only for unresolved inputs, while
    HTTP, database, and conversion errors always propagate. Confirmed PubMed DOI
    misses expire after pubmed_miss_expiry_days (default 7); zero disables caching.
    refresh_pubmed_misses=True bypasses negative mappings and HTTP search caches.
    cutoff_date is an inclusive publication-date bound for every source, including
    DOI-only Crossref results. Filtered future results do not count as unresolved.
    Missing normalized dates raise when a cutoff is requested.
    """
    cutoff = parse_cutoff_date(cutoff_date)
    requests = [(original, *_identifier(original)) for original in ids]
    if not requests:
        return pd.DataFrame(columns=ABSTRACT_COLUMNS)
    db_conn = conn if conn is not None else connect()
    try:
        if conn is None:
            create_metadata_table(db_conn)
            pubmed_abstracts.create_db_table(db_conn)
            crossref_abstracts.create_db_table(db_conn)

        doi_inputs = list(dict.fromkeys(value for _, kind, value in requests if kind == "doi"))
        doi_matches = (
            _dois_to_pmids(
                doi_inputs,
                db_conn,
                expiry_days=pubmed_miss_expiry_days,
                force_refresh=refresh_pubmed_misses,
            )
            if doi_inputs
            else {}
        )
        ncbi_ids = list(
            dict.fromkeys(
                [value for _, kind, value in requests if kind != "doi"]
                + [pmid for matches in doi_matches.values() for pmid in matches]
            )
        )
        metadata = get_metadata(ncbi_ids, db_conn, strict=False) if ncbi_ids else []
        by_pmid = {str(row["pmid"]): row for row in metadata if str(row.get("pmid", "")).isdigit()}
        by_pmcid = {row["pmcid"]: row for row in metadata if row.get("pmcid")}

        candidates = []
        for original, kind, value in requests:
            meta = by_pmid.get(value, {}) if kind == "pmid" else by_pmcid.get(value, {})
            if kind == "doi":
                pmids = doi_matches[value]
                doi = value
            elif kind == "pmid":
                pmids = [value]
                doi = _doi(meta.get("doi"))
            else:
                pmid = str(meta.get("pmid", ""))
                pmids = [pmid] if pmid.isdigit() else []
                doi = _doi(meta.get("doi"))
            candidates.append(
                {
                    "requested_id": original,
                    "kind": kind,
                    "pmids": pmids,
                    "doi": doi,
                    "pmcid": value if kind == "pmcid" else meta.get("pmcid"),
                }
            )

        pmids = list(dict.fromkeys(pmid for item in candidates for pmid in item["pmids"]))
        pubmed_rows = []
        if pmids:
            pubmed_abstracts.load_abstracts_from_api(db_conn, pmids)
            cached = pubmed_abstracts.get_abstracts_from_db(db_conn, pmids)
            with_abstract = [row for row in cached if _has_pubmed_abstract(row)]
            pubmed_rows = pubmed_abstracts._populate_formats(db_conn, with_abstract)
        available = {str(row["pmid"]): row for row in pubmed_rows if _usable(row)}

        # PMC full text is used only for explicit PMCID inputs missing PubMed abstracts.
        pending_pmcids = list(
            dict.fromkeys(
                item["pmcid"]
                for item in candidates
                if item["kind"] == "pmcid" and not any(pmid in available for pmid in item["pmids"])
            )
        )
        pmc_rows = {}
        if pending_pmcids:
            if conn is None:
                pmc.create_db_table(db_conn)
            documents = pmc.load_documents_from_api(db_conn, pending_pmcids)
            # Prefer publisher XML over manuscript/OCR when several versions exist.
            documents = sorted(
                documents,
                key=lambda row: (
                    bool(row.get("is_historical_ocr")),
                    bool(row.get("is_manuscript")),
                ),
            )
            for document in documents:
                if document["pmcid"] not in pmc_rows:
                    abstract = _pmc_abstract(document)
                    if abstract is not None:
                        pmc_rows[document["pmcid"]] = abstract

        # Resolve missing DOI metadata only for articles that need fallback.
        need_doi = [
            item
            for item in candidates
            if not any(pmid in available for pmid in item["pmids"])
            and not (item["kind"] == "pmcid" and item["pmcid"] in pmc_rows)
            and not item["doi"]
        ]
        pending_pmids = list(dict.fromkeys(pmid for item in need_doi for pmid in item["pmids"]))
        resolved_dois = _pmids_to_dois(pending_pmids, db_conn) if pending_pmids else {}
        for item in need_doi:
            item["doi"] = next(
                (resolved_dois[pmid] for pmid in item["pmids"] if resolved_dois.get(pmid)), None
            )
        fallback_dois = list(
            dict.fromkeys(
                item["doi"]
                for item in candidates
                if item["doi"]
                and not any(pmid in available for pmid in item["pmids"])
                and not (item["kind"] == "pmcid" and item["pmcid"] in pmc_rows)
            )
        )
        crossref_rows = {}
        if fallback_dois:
            frame = _get_crossref_abstracts(
                fallback_dois,
                db_conn,
                strict=False,
                session=crossref_session,
                mailto=mailto,
                api_token=api_token,
            )
            crossref_rows = {row["doi"]: row for row in frame.to_dict("records") if _usable(row)}

        result = []
        missing = []
        for item in candidates:
            found = False
            for pmid in item["pmids"]:
                if pmid not in available:
                    continue
                meta = {
                    key: value
                    for key, value in by_pmid.get(pmid, {}).items()
                    if key not in {"id", "last_updated_at"}
                }
                row = {
                    **meta,
                    **available[pmid],
                    "source": "pubmed",
                    "requested_id": item["requested_id"],
                }
                row["doi"] = _doi(row.get("doi")) or item["doi"]
                row["pmcid"] = row.get("pmcid") or item["pmcid"]
                result.append(row)
                found = True
            if found:
                continue
            if item["kind"] == "pmcid" and item["pmcid"] in pmc_rows:
                pmid = item["pmids"][0] if len(item["pmids"]) == 1 else None
                meta = {
                    key: value
                    for key, value in by_pmcid.get(item["pmcid"], {}).items()
                    if key not in {"id", "last_updated_at"}
                }
                row = {
                    **meta,
                    **pmc_rows[item["pmcid"]],
                    "pmid": pmid,
                    "doi": item["doi"],
                    "requested_id": item["requested_id"],
                }
                result.append(row)
                continue
            fallback = crossref_rows.get(item["doi"])
            if fallback:
                row = {**fallback, "source": "crossref", "requested_id": item["requested_id"]}
                unique_pmid = item["pmids"][0] if len(item["pmids"]) == 1 else None
                row["pmid"] = unique_pmid
                row["pmcid"] = item["pmcid"] or by_pmid.get(unique_pmid, {}).get("pmcid")
                result.append(row)
            else:
                missing.append(item["requested_id"])
        if strict and missing:
            raise ValueError(f"Abstracts unavailable after PubMed, PMC and Crossref: {missing}")
        if cutoff is not None:
            for row in result:
                if row["source"] == "crossref":
                    row["pubdate_search"] = crossref_abstracts.normalized_publication_date(row)
        frame = pd.DataFrame.from_records(result, columns=ABSTRACT_COLUMNS)
        if cutoff is not None:
            frame = pubmed_abstracts._filter_metadata_by_cutoff(frame, cutoff)
        return frame.astype(object).where(lambda frame: frame.notna(), None).reset_index(drop=True)

    finally:
        if conn is None:
            db_conn.close()
