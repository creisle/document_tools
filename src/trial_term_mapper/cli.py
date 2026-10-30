import argparse
import json
from pathlib import Path

import pandas as pd
from tqdm.auto import tqdm

from .config import cache_dir
from .gkb import add_connection_arguments
from .mapper import MODEL_NAME, NpEncoder, SapBERTMapper


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-dir", help="Index directory (overrides TRIAL_TERM_MAPPER_CACHE_DIR)"
    )
    parser.add_argument("--model", default=MODEL_NAME)
    commands = parser.add_subparsers(dest="command", required=True)

    sync = commands.add_parser("sync")
    sync.add_argument("--entity-type", choices=["disease", "therapy"], required=True)
    sync.add_argument("--terms", help="CSV snapshot (defaults to cached ENTITY_terms.csv)")
    sync.add_argument("--batch-size", type=int, default=128)
    sync.add_argument("--rebuild", action="store_true")

    search = commands.add_parser("search")
    search.add_argument("--text", required=True, help="JSONL with term and entity_type fields")
    search.add_argument("--output", required=True, help="Output JSONL file")
    search.add_argument("--top-k", type=int, default=5)
    search.add_argument("--min-similarity", type=float)
    for command in (sync, search):
        command.add_argument("--base-dir", default=argparse.SUPPRESS)
        command.add_argument("--model", default=argparse.SUPPRESS)

    export = commands.add_parser("export", help="Export current GraphKB terms")
    export.add_argument("entity_type", choices=["disease", "therapy"])
    export.add_argument("output", nargs="?")
    add_connection_arguments(export)
    export.add_argument("--base-dir", default=argparse.SUPPRESS)

    refresh = commands.add_parser("refresh", help="Export GraphKB terms and sync indexes")
    refresh.add_argument(
        "--entity-types", nargs="+", choices=["disease", "therapy"], default=["disease", "therapy"]
    )
    add_connection_arguments(refresh)
    refresh.add_argument("--batch-size", type=int, default=128)
    refresh.add_argument("--rebuild", action="store_true")
    refresh.add_argument("--base-dir", default=argparse.SUPPRESS)
    refresh.add_argument("--model", default=argparse.SUPPRESS)

    settings = commands.add_parser("settings", help="Print configured settings and cache paths")
    settings.add_argument("--base-dir", default=argparse.SUPPRESS)
    settings.add_argument("--model", default=argparse.SUPPRESS)
    settings.add_argument("--url")
    settings.add_argument("--username")

    args = parser.parse_args()
    args.base_dir = cache_dir(args.base_dir)
    if args.command == "settings":
        from .config import print_settings

        print_settings(args.base_dir, args.model, args.url, args.username)
        return
    Path(args.base_dir).mkdir(parents=True, exist_ok=True)

    if args.command == "export":
        from .gkb import export_terms

        export_terms(
            args.entity_type, args.output, args.base_dir, args.url, args.username, args.password
        )
        return

    if args.command == "refresh":
        from .gkb import refresh

        refresh(
            args.entity_types,
            args.base_dir,
            args.url,
            args.username,
            args.model,
            args.batch_size,
            args.rebuild,
            password=args.password,
        )
        return

    mapper = SapBERTMapper(model_name=args.model)
    if args.command == "sync":
        mapper.sync(
            args.entity_type,
            terms_path=args.terms,
            base_dir=args.base_dir,
            batch_size=args.batch_size,
            rebuild=args.rebuild,
        )
        return

    input_path = Path(args.text)
    output_path = Path(args.output)
    if not input_path.is_file():
        raise FileNotFoundError(f"Input JSONL not found: {input_path}")
    queries = pd.read_json(input_path, lines=True).fillna("")
    required = {"term", "entity_type"}
    missing = required - set(queries.columns)
    if missing:
        raise ValueError(f"Missing columns: {sorted(missing)}")
    queries["term"] = queries["term"].str.strip()
    queries["entity_type"] = queries["entity_type"].str.strip().str.lower()
    invalid = queries.loc[~queries["entity_type"].isin(["disease", "therapy"]), "entity_type"]
    if len(invalid):
        raise ValueError(f"Invalid entity_type values: {sorted(set(invalid))}")

    dedup_df = queries[["term", "entity_type"]].drop_duplicates().reset_index(drop=True)
    records = [None] * len(dedup_df)
    for entity_type, group in dedup_df.groupby("entity_type", sort=False):
        mapper.load(entity_type, base_dir=args.base_dir)
        for row_index, row in tqdm(
            group.iterrows(), total=len(group), desc=f"mapping {entity_type} terms"
        ):
            term = row["term"]
            matches = mapper.search(term, args.top_k, args.min_similarity) if term else []
            records[row_index] = {"term": term, "entity_type": entity_type, "matches": matches}

    result_df = pd.DataFrame.from_records(records).merge(
        queries, on=["term", "entity_type"], how="right"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as outfile:
        for record in result_df.to_dict("records"):
            outfile.write(json.dumps(record, ensure_ascii=False, cls=NpEncoder) + "\n")
    print(f"Wrote matches to {output_path}")
