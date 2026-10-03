import argparse
import logging
import os
import sqlite3
from typing import Literal

from .ncbi_util import BASE_DATA_FOLDER

Partition = Literal["train", "test", "dev", "unassigned"]

DB_FILE = os.path.join(BASE_DATA_FOLDER, "pmc", "articles_db.sqlite")


def connect(db_file=DB_FILE, read_only=False, **kwargs) -> sqlite3.Connection:
    if not os.path.exists(db_file):
        raise AssertionError(f"DB sqlite file does not exist: {db_file}")
    if read_only:
        db_file = f"file:{db_file}?mode=ro"
        kwargs["uri"] = True
    db_conn = sqlite3.connect(db_file, **kwargs)
    db_conn.row_factory = sqlite3.Row
    return db_conn


def init_tables(db_file=DB_FILE):
    from . import abstracts, pmc

    conn = sqlite3.connect(db_file)
    try:
        with conn:
            abstracts.create_db_table(conn)
            pmc.create_db_table(conn)

    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOGLEVEL", "info").upper())
    parser = argparse.ArgumentParser()
    parser.add_argument("--db_file", default=DB_FILE)
    args = parser.parse_args()
    init_tables(args.db_file)
