"""Export GraphKB disease terms and refresh the trial-condition normalization index."""

import os
import re
import tempfile
from pathlib import Path

import pandas as pd
from filelock import FileLock
from pori_python.graphkb.util import GraphKBConnection

from .mapper import MODEL_NAME, SapBERTMapper, cache_dir, terms_path

DEFAULT_URL = "https://graphkbstaging-api.bcgsc.ca/api"
COLUMNS = ["concept_id", "ontology", "preferred_name", "synonym"]


def connection_options(url=None, username=None, password=None):
    url = url if url is not None else os.environ.get("GRAPHKB_URL") or DEFAULT_URL
    username = username if username is not None else os.environ.get("GRAPHKB_USER")
    password = password if password is not None else os.environ.get("GRAPHKB_PASS")
    missing = []
    if not username:
        missing.append("--username or GRAPHKB_USER")
    if not password:
        missing.append("--password or GRAPHKB_PASS")
    if missing:
        raise ValueError(f"Missing GraphKB credentials: {', '.join(missing)}")
    return {"url": url, "username": username, "password": password}


def terms_to_frame(terms):
    df = pd.json_normalize(terms)
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)
    for column in ("name", "sourceId", "sourceIdVersion", "source.name"):
        if column not in df:
            df[column] = ""
        df[column] = df[column].fillna("").astype(str)
    for column in ("alias", "deprecated"):
        if column not in df:
            df[column] = False
        df[column] = df[column].fillna(False).astype(bool)

    df = df.loc[
        (df["source.name"] != "clinicaltrials.gov")
        & df.name.str.strip().ne("")
        & ~df.name.str.match(r"^[cC]\d+$")
        & df.name.ne(df.sourceId)
    ].copy()

    df["_version"] = df.sourceIdVersion.map(
        lambda value: tuple(
            (0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", value)
        )
    )
    preferred = (
        df.sort_values(
            ["_version", "alias", "deprecated", "name"],
            ascending=[False, True, True, True],
            kind="stable",
        )
        .drop_duplicates(["source.name", "sourceId"])
        .rename(columns={"name": "preferred_name"})
    )
    df = df.merge(
        preferred[["sourceId", "source.name", "preferred_name"]],
        on=["sourceId", "source.name"],
        how="left",
        validate="many_to_one",
    )

    return (
        df.rename(columns={"source.name": "ontology", "sourceId": "concept_id", "name": "synonym"})[
            COLUMNS
        ]
        .drop_duplicates()
        .sort_values(["ontology", "concept_id", "preferred_name", "synonym"], kind="stable")
        .reset_index(drop=True)
    )


def export_terms(output=None, base_dir=None, url=None, username=None, password=None):
    """Export the current GraphKB disease terms to CSV."""
    options = connection_options(url, username, password)
    base = cache_dir(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    destination = Path(output).expanduser() if output is not None else terms_path(base)

    connection = GraphKBConnection(
        **options,
        cache_name=str(base / "graphkb_requests.sqlite"),
        use_global_cache=True,
        limiter_kwargs={"per_second": 2},
    )
    terms = connection.query(
        {
            "target": "Disease",
            "returnProperties": [
                "name",
                "sourceId",
                "sourceIdVersion",
                "source.name",
                "deprecated",
                "alias",
            ],
        },
        limit=1000,
        paginate=True,
        force_refresh=True,
    )

    frame = terms_to_frame(terms)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary_path = Path(handle.name)
    try:
        frame.to_csv(temporary_path, index=False)
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    print(f"Exported {len(frame):,} disease terms to {destination}")
    return destination


def refresh(
    base_dir=None,
    url=None,
    username=None,
    password=None,
    model_name=None,
    batch_size=128,
    rebuild=False,
):
    """Export current GraphKB disease terms and sync the local vector index."""
    base = cache_dir(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    with FileLock(str(base / "refresh.lock")):
        source_terms_path = export_terms(
            base_dir=base, url=url, username=username, password=password
        )
        mapper = SapBERTMapper(model_name=model_name or MODEL_NAME)
        mapper.sync(
            source_terms_path=source_terms_path,
            base_dir=base,
            batch_size=batch_size,
            rebuild=rebuild,
        )
