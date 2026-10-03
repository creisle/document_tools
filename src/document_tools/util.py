import json
import logging
import os
import sqlite3
import subprocess
import uuid
from io import StringIO
from uuid import UUID

import bioc
import numpy as np
import pandas as pd
import tqdm

from .config import CACHE_DIR
from bioconverters.pmcxml import pmcxml2bioc
from bioconverters.pubmedxml import pubmedxml2bioc

INVALID_PUBMED_IDS = {
    "27577079": "28947956",
    "27556863": "28978004",
    "22713161": "25998099",
}

CACHE_FILE = str(CACHE_DIR / "requests_cache.sqlite")
MAX_iNSERT_ROWS = 500


def append_df_to_sql(
    df, tablename: str, conn: sqlite3.Connection, no_progress_bar: bool | None = None
) -> int:
    if no_progress_bar is None:
        # set reasonable default for displaying progress bar
        no_progress_bar = len(df) < 5 * MAX_iNSERT_ROWS
    chunks = [df[i : i + MAX_iNSERT_ROWS] for i in range(0, len(df), MAX_iNSERT_ROWS)]
    rows_inserted = 0
    for chunk_df in tqdm.tqdm(chunks, disable=no_progress_bar):
        rows_inserted += chunk_df.to_sql(
            tablename, conn, index=False, if_exists="append"
        )
    return rows_inserted


def compute_overlap(range1, range2):
    overlap = min(range1[1], range2[1]) - max(range1[0], range2[0])
    if overlap < 0:
        return 0
    return overlap


class NpEncoder(json.JSONEncoder):
    def default(self, obj):  # pyright: ignore[reportIncompatibleMethodOverride]
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, set):
            return list(obj)
        if isinstance(obj, UUID):
            return str(obj)
        if isinstance(obj, pd.Timestamp):
            return str(obj)

        try:
            if np.isnan(obj):
                return None
        except TypeError:
            pass
        try:
            return obj.to_json()
        except AttributeError:
            pass
        return super().default(obj)


def dump_records(df) -> list[dict]:
    df = df.astype(object).where(pd.notnull(df), None)
    records = df.to_dict("records")
    return records


def dump_json_to_str(obj):
    return json.dumps(obj, sort_keys=True, cls=NpEncoder)


def dump_jsonl(df, filename):
    """
    pandas does some weird escaping if you use its built-in method
    """
    records = dump_records(df)
    if filename.endswith(".gz"):
        jsonl_output = filename[:-3]
    else:
        jsonl_output = filename
    if not os.path.exists(os.path.dirname(filename)) and os.path.dirname(filename):
        os.makedirs(os.path.dirname(filename))
    logging.info(f"writing: {jsonl_output}")
    with open(jsonl_output, "w") as fh:
        rows = []
        for record in records:
            try:
                rows.append(dump_json_to_str(record))
            except TypeError as err:
                logging.error(
                    f"failed to JSON serialize the following record: {record}"
                )
                raise err
        fh.write("\n".join(rows) + "\n")
    if filename.endswith(".gz"):
        if os.path.exists(filename):
            os.remove(filename)
        logging.info(f"compressing {jsonl_output}")
        subprocess.check_call(["gzip", "-n", jsonl_output])


def read_jsonl(
    *filenames,
    lines=True,
    dtype=False,
    add_filename: bool = False,
    required_columns=None,
    pandas_read_json_options={},
):
    dfs = []
    for filename in filenames:
        logging.info(f"reading: {filename}")
        try:
            df = pd.read_json(
                filename, lines=lines, dtype=dtype, **pandas_read_json_options
            )
        except UnicodeDecodeError as err:
            rows = []
            with open(filename, "r") as fh:
                logging.error(
                    f"reading line by line to find source of decoding error: {err}"
                )
                for i, line in enumerate(fh.readlines()):
                    try:
                        rows.append(json.loads(line))
                    except UnicodeDecodeError as sub_err:
                        logging.error(f"error on line index: {i}")
                        raise sub_err
            df = pd.DataFrame.from_records(rows)

        if df.shape[0] > 0 and required_columns is not None:
            missing = set(required_columns) - set(df.columns)
            if missing:
                raise ValueError(f"missing required column(s): {missing}")

        if add_filename:
            df["filename"] = filename
        dfs.append(df)
    return pd.concat(dfs)


def chunk_text(text: str, chunk_size=1000, chunk_overlap=100):
    if text is None or pd.isnull(text):
        return None

    chunk_start = 0
    chunks = []
    while chunk_start < len(text):
        chunk = {
            "start": chunk_start,
            "text": text[chunk_start : chunk_start + chunk_size],
        }
        chunk["end"] = chunk["start"] + len(chunk["text"])
        chunks.append(chunk)
        chunk_start += chunk_size - chunk_overlap

    return chunks


def convert_bioc_to_plaintext(bioc_xml):
    doc = bioc.loads(bioc_xml).documents

    if doc is None or len(doc) < 1:
        return None
    doc = doc[0]
    return "".join([p.text for p in doc.passages])


def get_plaintext_abstract_from_bioc(bioc_xml, source="pubmed"):
    doc = bioc.loads(bioc_xml).documents

    if doc is None or len(doc) < 1:
        return None
    doc = doc[0]
    section_names = {p.infons["section"] for p in doc.passages}
    if source != "pubmed":
        assert "abstract" in section_names, (
            f'failed to find "abstract" in section names: {section_names}'
        )
        abstract_passage_index = max(
            [i for i, p in enumerate(doc.passages) if p.infons["section"] == "abstract"]
        )

        text = "".join([p.text for p in doc.passages[: abstract_passage_index + 1]])
    else:
        text = "".join([p.text for p in doc.passages])
    return text


def get_unique_id(content: str) -> str:
    # Generates the exact same ID every time for identical content
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, content))


def convert_xml_to_bioc(xml, xml_source):
    col = bioc.BioCCollection()
    if xml_source.startswith("pmc"):
        for doc in pmcxml2bioc(
            StringIO(xml),
            all_xml_path_infon=False,
            mark_citations=False,
            trim_sentences=False,
            normalize_tables=False,
        ):
            col.add_document(doc)
    elif xml_source == "pubmed":
        for doc in pubmedxml2bioc(StringIO(xml), trim_sentences=False):
            col.add_document(doc)
    else:
        raise NotImplementedError(
            f"unable to convert to bioc for source type ({xml_source})"
        )
    return bioc.dumps(col)
