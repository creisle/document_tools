"""CLI for exporting raw trial conditions and importing ontology mappings."""

import argparse
from pathlib import Path

from document_tools.trial_condition_normalization import export_conditions, import_mappings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--export", type=Path, metavar="CSV", help="export distinct condition names")
    group.add_argument("--import-csv", type=Path, metavar="CSV", help="load normalized mappings")
    parser.add_argument(
        "--mapper-version", help="optional version of the normalization package/index"
    )
    args = parser.parse_args()

    from document_tools.clients.clinical_trials import connect

    with connect(read_only=bool(args.export)) as conn:
        if args.export:
            print(
                f"exported {export_conditions(conn, args.export)} unique conditions to {args.export}"
            )
        else:
            stats = import_mappings(conn, args.import_csv, mapper_version=args.mapper_version)
            print(
                f"processed {stats['input_rows']} mapping rows; stored "
                f"{stats['mappings']} condition mappings"
            )


if __name__ == "__main__":
    main()
