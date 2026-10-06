import json
import logging
import os
import subprocess
import uuid
from collections.abc import Iterable
from typing import TypeVar
from uuid import UUID

import numpy as np
import pandas as pd

from .config import HTTP_CACHE_FILE

INVALID_PUBMED_IDS = {"27577079": "28947956", "27556863": "28978004", "22713161": "25998099"}

CACHE_FILE = str(HTTP_CACHE_FILE)
MAX_iNSERT_ROWS = 500


T = TypeVar("T")


def dedup_list(values: Iterable[T]) -> list[T]:
    """Return values with duplicates removed while preserving first-seen order."""
    return list(dict.fromkeys(values))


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
                logging.error(f"failed to JSON serialize the following record: {record}")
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
            df = pd.read_json(filename, lines=lines, dtype=dtype, **pandas_read_json_options)
        except UnicodeDecodeError as err:
            rows = []
            with open(filename) as fh:
                logging.error(f"reading line by line to find source of decoding error: {err}")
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
        chunk = {"start": chunk_start, "text": text[chunk_start : chunk_start + chunk_size]}
        chunk["end"] = chunk["start"] + len(chunk["text"])
        chunks.append(chunk)
        chunk_start += chunk_size - chunk_overlap

    return chunks


def get_unique_id(content: str) -> str:
    # Generates the exact same ID every time for identical content
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, content))
