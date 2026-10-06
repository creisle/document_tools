"""Small PostgreSQL persistence helpers; intentionally no ORM dependency."""

from typing import Any

import pandas as pd
import psycopg
import tqdm
from psycopg import Connection, sql
from psycopg.rows import dict_row

from ..config import DATABASE_CONFIG

MAX_INSERT_ROWS = 500


def connect(*, read_only: bool = False, **kwargs) -> Connection[dict[str, Any]]:
    """Connect to the configured PostgreSQL database."""
    conn = psycopg.connect(DATABASE_CONFIG.url, row_factory=dict_row, autocommit=True, **kwargs)  # type: ignore
    if read_only:
        conn.execute("SET default_transaction_read_only = on")
    return conn  # type: ignore


def _dump_records(df: pd.DataFrame) -> list[dict]:
    return df.astype(object).where(pd.notnull(df), None).to_dict("records")


def append_df_to_sql(
    df,
    tablename: str,
    conn: Connection[dict[str, Any]],
    no_progress_bar: bool | None = None,
    *,
    conflict_columns: list[str] | None = None,
    update_columns: list[str] | None = None,
) -> int:
    """Insert a dataframe into PostgreSQL in chunks with optional upsert."""
    if df.empty:
        return 0

    columns = list(df.columns)
    if no_progress_bar is None:
        no_progress_bar = len(df) < 5 * MAX_INSERT_ROWS

    query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(tablename),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() for _ in columns),
    )

    if conflict_columns:
        conflict = sql.SQL(", ").join(map(sql.Identifier, conflict_columns))
        if update_columns:
            assignments = [
                sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(col), sql.Identifier(col))
                for col in update_columns
            ]
            assignments.append(sql.SQL("last_updated_at = CURRENT_TIMESTAMP"))
            query += sql.SQL(" ON CONFLICT ({}) DO UPDATE SET {}").format(
                conflict, sql.SQL(", ").join(assignments)
            )
        else:
            query += sql.SQL(" ON CONFLICT ({}) DO NOTHING").format(conflict)

    rows_inserted = 0
    chunks = [df[i : i + MAX_INSERT_ROWS] for i in range(0, len(df), MAX_INSERT_ROWS)]
    for chunk_df in tqdm.tqdm(chunks, disable=no_progress_bar):
        records = _dump_records(chunk_df)
        with conn.cursor() as cur:
            cur.executemany(query, [[record[col] for col in columns] for record in records])
        rows_inserted += len(records)
    return rows_inserted
