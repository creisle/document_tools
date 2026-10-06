"""Refresh stored ClinicalTrials.gov records.

Only trials already present in the local trial database are updated.

Examples
--------
Refresh stored trials that ClinicalTrials.gov reports as updated in the
last 8 days::

    python scripts/update_trials.py --days 8

Refresh stored trials that have not been checked in the last 30 days::

    python scripts/update_trials.py --expiry-days 30

Show what would be refreshed without modifying the database::

    python scripts/update_trials.py --days 8 --dry-run
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime, timedelta

from document_tools.clients.clinical_trials import (
    TRIAL_LOOKUP_TABLE_NAME,
    TRIAL_TABLE_NAME,
    connect,
    get_trials_updated_since,
    load_trials_to_db,
)
from document_tools.types import DbConnection

LOGGER = logging.getLogger(__name__)


def get_stored_trial_ids(conn: DbConnection) -> list[str]:
    """Return all NCT IDs currently represented in trial storage."""
    rows = conn.execute(
        f"SELECT DISTINCT nct_id FROM {TRIAL_TABLE_NAME} ORDER BY nct_id"
    ).fetchall()
    return [str(row["nct_id"]).upper() for row in rows]


def get_expired_trial_ids(conn: DbConnection, expiry_days: int) -> list[str]:
    """Return stored trials that have not been checked within the specified number of days."""
    if expiry_days < 0:
        raise ValueError("expiry_days cannot be negative")

    rows = conn.execute(
        f"""
        SELECT DISTINCT trial.nct_id
        FROM {TRIAL_TABLE_NAME} AS trial
        LEFT JOIN {TRIAL_LOOKUP_TABLE_NAME} AS lookup ON lookup.nct_id = trial.nct_id
        WHERE lookup.last_checked_at IS NULL
           OR lookup.last_checked_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')
        ORDER BY trial.nct_id
        """,
        [expiry_days],
    ).fetchall()
    return [str(row["nct_id"]).upper() for row in rows]


def get_trials_to_update(
    conn: DbConnection, *, days: int | None = None, expiry_days: int | None = None
) -> list[str]:
    """Return stored trial IDs that should be refreshed."""
    if (days is None) == (expiry_days is None):
        raise ValueError("specify exactly one of days=<int> or expiry_days=<int>")

    if expiry_days is not None:
        return get_expired_trial_ids(conn, expiry_days)

    assert days is not None
    if days < 1:
        raise ValueError("days must be at least 1")

    stored_ids = get_stored_trial_ids(conn)
    if not stored_ids:
        return []

    updated_after = (datetime.now(UTC).date() - timedelta(days=days)).isoformat()
    LOGGER.info("checking ClinicalTrials.gov for records updated since %s", updated_after)

    updated_ids = set(get_trials_updated_since(updated_after))
    return [nct_id for nct_id in stored_ids if nct_id in updated_ids]


def update_trials(
    days: int | None = None,
    expiry_days: int | None = None,
    chunk_size: int = 100,
    dry_run: bool = False,
) -> int:
    """Refresh selected locally stored trials and return the number selected."""
    conn = connect()

    try:
        stored_ids = get_stored_trial_ids(conn)
        LOGGER.info("%d trials currently stored", len(stored_ids))

        trial_ids = get_trials_to_update(conn, days=days, expiry_days=expiry_days)
        LOGGER.info("%d stored trials selected for refresh", len(trial_ids))

        if not trial_ids:
            return 0

        if dry_run:
            for nct_id in trial_ids:
                print(nct_id)
            return len(trial_ids)

        load_trials_to_db(
            conn, trial_ids, chunk_size=chunk_size, only_missing=False, force_refresh=True
        )
        conn.commit()

        LOGGER.info("finished refreshing %d trials", len(trial_ids))
        return len(trial_ids)
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--days",
        type=int,
        help="Refresh locally stored trials reported by ClinicalTrials.gov as updated within the last N days",
    )
    mode.add_argument(
        "--expiry-days",
        type=int,
        help="Refresh stored trials that have not been checked within the last N days",
    )

    parser.add_argument(
        "--chunk-size",
        type=int,
        default=100,
        help="Number of trial records to refresh per database batch",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print selected NCT IDs without updating them"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    update_trials(
        days=args.days,
        expiry_days=args.expiry_days,
        chunk_size=args.chunk_size,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
