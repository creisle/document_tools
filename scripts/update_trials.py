"""Incrementally sync all newly posted/updated ClinicalTrials.gov trials.

After the one-time Hugging Face import seeds ``trial_sync_state``, run::

    python scripts/update_trials.py

Repeat runs use the stored watermark, fetching changed trials (including newly
registered NCT IDs) and inserting only previously unseen dated versions.

    python scripts/update_trials.py --dry-run
    python scripts/update_trials.py --since 2026-09-01

The optional --since is for recovery and cannot move the window forward past
its saved watermark. The inclusive boundary deliberately rechecks one date.
"""

from __future__ import annotations

import argparse
import logging

from document_tools.clients.clinical_trials import update_changed_trials_in_db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since", help="Override the lower date (YYYY-MM-DD) for recovery; cannot skip ahead"
    )
    parser.add_argument("--chunk-size", type=int, default=100)
    parser.add_argument(
        "--dry-run", action="store_true", help="List changed NCT IDs without fetching or writing"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    count = update_changed_trials_in_db(
        chunk_size=args.chunk_size, since_date=args.since, dry_run=args.dry_run
    )
    logging.info("processed update discovery for %d NCT IDs", count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
