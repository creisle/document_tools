"""Export the current GraphKB term snapshot for incremental index sync."""

import argparse
import os
import re
import tempfile
from pathlib import Path

import pandas as pd
from filelock import FileLock

from .config import ENTITY_TYPES, cache_dir

DEFAULT_URL = "https://graphkbstaging-api.bcgsc.ca/api"
COLUMNS = ["concept_id", "ontology", "preferred_name", "synonym"]


def add_connection_arguments(parser):
    parser.add_argument("--url", help="GraphKB API URL (default: GRAPHKB_URL or staging API)")
    parser.add_argument("--username", help="GraphKB username (default: GRAPHKB_USER)")
    parser.add_argument("--password", help="GraphKB password (default: GRAPHKB_PASS)")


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

    # Use a natural sort so version 10 follows version 9 rather than version 1.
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


def export_terms(entity_type, output=None, base_dir=None, url=None, username=None, password=None):
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"Invalid entity_type: {entity_type}")
    options = connection_options(url, username, password)
    try:
        from pori_python.graphkb.util import GraphKBConnection
    except ImportError as error:
        raise ImportError("GraphKB export requires: poetry install -E pori-python") from error

    base = cache_dir(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    destination = (
        Path(output).expanduser() if output is not None else base / f"{entity_type}_terms.csv"
    )

    connection = GraphKBConnection(
        **options,
        cache_name=str(base / "graphkb_requests.sqlite"),
        use_global_cache=True,
        limiter_kwargs={"per_second": 2},
    )
    terms = connection.query(
        {
            "target": entity_type.title(),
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
    print(f"Exported {len(frame):,} terms to {destination}")
    return destination


def refresh(
    entity_types=ENTITY_TYPES,
    base_dir=None,
    url=None,
    username=None,
    model_name=None,
    batch_size=128,
    rebuild=False,
    password=None,
):
    from .mapper import MODEL_NAME, SapBERTMapper

    base = cache_dir(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    with FileLock(str(base / "refresh.lock")):
        mapper = SapBERTMapper(model_name=model_name or MODEL_NAME)
        for entity_type in entity_types:
            terms_path = export_terms(
                entity_type, base_dir=base, url=url, username=username, password=password
            )
            mapper.sync(
                entity_type,
                terms_path=terms_path,
                base_dir=base,
                batch_size=batch_size,
                rebuild=rebuild,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entity_type", choices=ENTITY_TYPES)
    parser.add_argument("output", nargs="?")
    parser.add_argument("--base-dir")
    add_connection_arguments(parser)
    args = parser.parse_args()
    export_terms(
        args.entity_type, args.output, args.base_dir, args.url, args.username, args.password
    )


if __name__ == "__main__":
    main()
