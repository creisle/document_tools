"""
Get sentence/PMID pairs from the text. Get the corresponding PubMed article, trial ID, etc, reformat them as claim/source pairs
"""

import argparse
import logging
import re
from functools import lru_cache
from typing import Literal, TypedDict

import pandas as pd
import pysbd
from bs4 import BeautifulSoup
from markdown import markdown

seg = pysbd.Segmenter(language="en", clean=False)


class CitationRow(TypedDict):
    sentence_index: int
    citation_type: Literal["pubmed", "pmc", "doi", "other", "nct"]
    citation_id: str  # the document ID used in the citation
    cited_text: str  # text with the citations removed
    sentence: str  # original text
    preceding_context: str  # any text preciding the sentence without citations and not separated by newlines


@lru_cache(maxsize=4096)
def compile_pattern(patt, **kwargs):
    return re.compile(patt, **kwargs)


def convert_md2text(md_string: str) -> str:
    html = markdown(md_string)
    text = "".join(BeautifulSoup(html, features="html.parser").find_all(string=True))
    return text


def cleanup_citation_text(text: str) -> str:
    return text.strip()


def extract_document_mentions(text: str) -> list[str]:
    pattern = r"\b(PMC\d+|PMID(:|\s)?\d+|NCT\d+|http[^\s,;()]*|FDA[^\s,;()]*)"
    matches = []
    for match in re.finditer(pattern, text, flags=re.IGNORECASE):
        matches.append(re.sub(r"^PMID(:|\s)?", "", match.group(0), flags=re.IGNORECASE))
    return matches


def extract_citation_pairs(text: str) -> list[CitationRow]:
    """
    Returns: A list of dicts with the following fields
    - sentence_index
    - citation_type: Literal[doi, pubmed, pmc, nct, other]
    - citation_id
    - cited_text: text only, omitted any citations
    - sentence: includes the citation
    - preceding_context: any text preciding the sentence without citations and not separated by newlines
    """
    if pd.isnull(text) or text == "":
        return []
    sentences = seg.segment(text)

    citations = []

    for s_i, sentence in enumerate(sentences):
        curr_citations = []
        cited_text = ""
        last_end = 0
        for match in compile_pattern(
            r"\s*\((?P<cite>[^()]*(PMC|PMID|NCT\d+|http)[^()]*)\)",
            flags=re.IGNORECASE,
        ).finditer(sentence):
            cited_text += sentence[last_end : match.start()]
            last_end = match.end()
            for citation in compile_pattern(r"[;,]").split(match.group("cite")):
                citation = citation.strip()
                if citation.startswith("IPR-") or citation.lower().startswith(
                    "evidence level"
                ):
                    # evidence levels often get put in with the citation
                    continue
                m = compile_pattern(
                    r"(pmids?\s*:?\s*)?[cv]?(?P<pmid>\d+)", flags=re.IGNORECASE
                ).match(citation)
                if m:
                    curr_citations.append(("pubmed", m.group("pmid")))
                    continue
                m = compile_pattern(
                    r"pmids?:?\s*[cv]?(?P<pmid>\d+)", flags=re.IGNORECASE
                ).search(citation)
                if m:
                    curr_citations.append(("pubmed", m.group("pmid")))
                    continue
                m = compile_pattern(r"\b(nct\d+)\b", flags=re.IGNORECASE).search(
                    citation
                )
                if m:
                    curr_citations.append(("nct", m.group(1)))
                    continue
                m = compile_pattern(r"\b(pmc\d+)\b", flags=re.IGNORECASE).search(
                    citation
                )
                if m:
                    curr_citations.append(("pmc", m.group(1)))
                    continue
                m = compile_pattern(
                    r"^https://doi.org\S+$", flags=re.IGNORECASE
                ).search(citation)
                if m:
                    curr_citations.append(("doi", citation))
                    continue

                if (
                    "recruiting" in citation
                    or "active" in citation
                    or "USA" in citation
                ):
                    continue
                curr_citations.append(("other", citation))

        cited_text += sentence[last_end:]
        for citation_type, citation_id in curr_citations:
            citations.append(
                {
                    "sentence_index": s_i,
                    "citation_type": citation_type,
                    "citation_id": citation_id,
                    "cited_text": cited_text,
                }
            )

    cited_sentences = {c["sentence_index"] for c in citations}

    def get_preceding_context(sid):
        context = []
        curr_sid = sid - 1
        while (
            curr_sid >= 0
            and "\n" not in sentences[curr_sid]
            and curr_sid not in cited_sentences
        ):
            context.append(sentences[curr_sid])
            curr_sid -= 1
        return "".join(context[::-1])

    for citation in citations:
        citation["sentence"] = sentences[citation["sentence_index"]]
        citation["preceding_context"] = get_preceding_context(
            citation["sentence_index"]
        )

    return citations


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", help="text file to process")
    parser.add_argument("output", help="where to dump citation pairs")
    args = parser.parse_args()
    logging.info(f"reading: {args.input}")
    with open(args.input, "r") as fh:
        text = fh.read()
    if args.input.endswith(".md"):
        text = convert_md2text(text)
    df = pd.DataFrame.from_records(extract_citation_pairs(text))
    print(df[["citation_id", "citation_type", "sentence"]])
    for _, row in df[df.citation_type == "other"].iterrows():
        print(row["sentence"])
        print(row["citation_type"], row["citation_id"])
        print("\n\n")

    print(df["citation_type"].value_counts())

    logging.info(f"writing citation Ids to: {args.output}")
    with open(args.output, "w") as fh:
        fh.writelines(
            citation_id + "\n"
            for citation_id in df[df.citation_type != "other"].citation_id.unique()
        )


if __name__ == "__main__":
    main()
