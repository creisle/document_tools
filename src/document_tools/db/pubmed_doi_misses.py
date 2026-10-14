"""Expiring per-DOI cache of confirmed PubMed lookup misses."""

from ..types import DbConnection


def create_db_table(conn: DbConnection) -> None:
    conn.execute("""
CREATE TABLE IF NOT EXISTS pubmed_doi_misses (
    doi TEXT PRIMARY KEY,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
)
""")


def get_miss_status(conn: DbConnection, dois: list[str], expiry_days: int) -> dict[str, bool]:
    """Return freshness for cached misses; retain expired entries for refresh."""
    status = {}
    for start in range(0, len(dois), 200):
        chunk = dois[start : start + 200]
        placeholders = ", ".join(["%s"] * len(chunk))
        rows = conn.execute(
            "SELECT doi, checked_at > CURRENT_TIMESTAMP - %s::interval AS fresh "  # noqa: S608 -- generated placeholders only
            f"FROM pubmed_doi_misses WHERE doi IN ({placeholders})",
            [f"{expiry_days} days", *chunk],
        ).fetchall()
        status.update({row["doi"]: row["fresh"] for row in rows})
    return status


def save_misses(conn: DbConnection, dois: list[str]) -> None:
    """Upsert completed negative lookups in batches with a fresh timestamp."""
    for start in range(0, len(dois), 200):
        chunk = dois[start : start + 200]
        values = ", ".join(["(%s, CURRENT_TIMESTAMP)"] * len(chunk))
        conn.execute(
            f"INSERT INTO pubmed_doi_misses (doi, checked_at) VALUES {values} "  # noqa: S608 -- generated placeholders only
            "ON CONFLICT (doi) DO UPDATE SET checked_at = EXCLUDED.checked_at",
            chunk,
        )


def delete_misses(conn: DbConnection, dois: list[str]) -> None:
    """Remove stale negative mappings when a positive match is found."""
    for start in range(0, len(dois), 200):
        chunk = dois[start : start + 200]
        placeholders = ", ".join(["%s"] * len(chunk))
        conn.execute(
            f"DELETE FROM pubmed_doi_misses WHERE doi IN ({placeholders})",  # noqa: S608 -- generated placeholders only
            chunk,
        )
