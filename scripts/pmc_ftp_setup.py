"""Deprecated PMC bulk-data maintenance utility.

This script downloads, extracts, and optionally backfills the legacy NCBI PMC
bulk XML archives. NCBI currently exposes the OA bulk and author-manuscript
archives under ``/pub/pmc/deprecated``, so this functionality is retained only
for manual maintenance and is not part of the supported document_tools API.

Download and extract the filesystem cache::

    python scripts/pmc_ftp.py all

Backfill extracted XML into PostgreSQL::

    python scripts/pmc_ftp.py backfill
"""

from __future__ import annotations

import argparse
import logging
import re
import tarfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import requests
from tqdm import tqdm

from document_tools.config import CACHE_DATA_DIR
from document_tools.types import PMCDocumentInput

LOGGER = logging.getLogger(__name__)


OA_BULK_BASE_URL = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/deprecated/oa_bulk"
MANUSCRIPT_BASE_URL = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/deprecated/manuscript/xml"
OA_FILE_LIST_URL = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/deprecated/oa_file_list.csv"
HISTORICAL_OCR_URL = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/historical_ocr"
OA_FOLDERS = ("oa_comm", "oa_noncomm", "oa_other")


def _pmc_root(data_dir: str | Path | None = None) -> Path:
    return Path(data_dir or CACHE_DATA_DIR) / "pmc"


def _response_text(session: requests.Session, url: str) -> str:
    response = session.get(url)
    response.raise_for_status()
    return response.text


def _download_file(
    session: requests.Session, url: str, destination: Path, chunk_size: int = 1024 * 1024
) -> Path:
    """Download *url* atomically unless *destination* already exists."""
    if destination.exists():
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")

    response = session.get(url, stream=True)
    response.raise_for_status()

    try:
        with partial.open("wb") as fh:
            for chunk in response.iter_content(chunk_size=chunk_size):
                if chunk:
                    fh.write(chunk)

        partial.replace(destination)
    except Exception:
        partial.unlink(missing_ok=True)
        raise

    return destination


def _listing_links(session: requests.Session, url: str) -> list[str]:
    html = _response_text(session, url)
    return sorted(set(re.findall(r'href="([^"]+\.filelist\.csv)"', html)))


def _listing_chunk(session: requests.Session, url: str, link: str) -> pd.DataFrame:
    csv_url = f"{url.rstrip('/')}/{link}"

    response = session.get(csv_url)
    response.raise_for_status()

    from io import StringIO

    df = pd.read_csv(StringIO(response.text))

    tar_file = link.replace(".filelist.csv", ".tar.gz")

    df["tar_link"] = f"{url.rstrip('/')}/{tar_file}"

    match = re.search(r"\.(\d{4}-\d\d-\d\d)\.", link)

    if match is None:
        raise ValueError(f"Could not determine archive date from {link!r}")

    df["date"] = match.group(1)

    if "PMID" in df.columns:
        df = df.rename(columns={"PMID": "pmid"})

    return df


def _get_listing(session: requests.Session, url: str) -> pd.DataFrame:
    chunks = [_listing_chunk(session, url, link) for link in _listing_links(session, url)]

    if not chunks:
        raise RuntimeError(f"No PMC file listings found at {url}")

    df = pd.concat(chunks, ignore_index=True)

    dedupe = [c for c in ("AccessionID", "pmid") if c in df.columns]

    if dedupe:
        df = df.sort_values("date").drop_duplicates(dedupe, keep="last")

    if "pmid" in df.columns:
        df["pmid"] = df["pmid"].astype(str).fillna("")

    return df


def _write_listing(df: pd.DataFrame, filename: Path) -> None:
    filename.parent.mkdir(parents=True, exist_ok=True)

    df.to_json(filename, orient="records", lines=True, compression="gzip")


def _read_or_fetch_listing(session: requests.Session, url: str, filename: Path) -> pd.DataFrame:
    if filename.exists():
        return pd.read_json(filename, lines=True, compression="gzip", dtype=False)

    df = _get_listing(session, url)

    _write_listing(df, filename)

    return df


def _download_archives(session: requests.Session, listing: pd.DataFrame, output_dir: Path) -> None:
    links = list(dict.fromkeys(listing["tar_link"].tolist()))

    for url in tqdm(links, desc=output_dir.name, unit="archive"):
        url = str(url).replace("xml//", "xml/")

        _download_file(session, url, output_dir / url.rsplit("/", 1)[-1])


def download_oa_license_data(data_dir: str | Path | None = None, *, session=None) -> Path:
    """Download the PMC OA license/index CSV if it is not already present."""
    session = session or requests.Session()

    destination = _pmc_root(data_dir) / "oa_file_list.csv"

    return _download_file(session, OA_FILE_LIST_URL, destination)


def _historical_archive_links(session: requests.Session) -> list[str]:
    html = _response_text(session, HISTORICAL_OCR_URL)

    return sorted(set(re.findall(r'href="([^"]+\.tar\.gz)"', html)))


def download_historical_ocr(
    data_dir: str | Path | None = None, *, session: requests.Session | None = None
) -> Path:
    """Optionally download the PMC historical-OCR archives."""
    session = session or requests.Session()

    output_dir = _pmc_root(data_dir) / "historical_ocr"

    output_dir.mkdir(parents=True, exist_ok=True)

    links = _historical_archive_links(session)

    for name in tqdm(links, desc="historical_ocr", unit="archive"):
        _download_file(session, f"{HISTORICAL_OCR_URL}/{name}", output_dir / name)

    return output_dir


def download_pmc_ftp(
    data_dir: str | Path | None = None,
    *,
    session: requests.Session | None = None,
    include_historical_ocr: bool = False,
) -> Path:
    """Download optional PMC bulk XML archives and supporting index files.

    Existing files are left untouched, making the operation safe to rerun.
    Historical OCR is not downloaded unless explicitly requested.
    """
    session = session or requests.Session()

    pmc_root = _pmc_root(data_dir)
    pmc_root.mkdir(parents=True, exist_ok=True)

    download_oa_license_data(data_dir, session=session)

    for folder in OA_FOLDERS:
        output_dir = pmc_root / "oa_bulk" / folder

        url = f"{OA_BULK_BASE_URL}/{folder}/xml/"

        listing = _read_or_fetch_listing(session, url, output_dir / "listing.jsonl.gz")

        _download_archives(session, listing, output_dir)

    manuscript_dir = pmc_root / "author_manuscripts"

    listing = _read_or_fetch_listing(
        session, MANUSCRIPT_BASE_URL, manuscript_dir / "listing.jsonl.gz"
    )

    _download_archives(session, listing, manuscript_dir)

    if include_historical_ocr:
        download_historical_ocr(data_dir, session=session)

    return pmc_root


def _archive_date(path: Path) -> str:
    match = re.search(r"\d{4}-\d\d-\d\d", path.name)

    if match is None:
        raise ValueError(f"Could not determine archive date from {path.name!r}")

    return match.group(0)


def _safe_extract(archive: Path, output_dir: Path) -> None:
    marker = archive.with_name(archive.name + ".EXTRACTED")

    if marker.exists():
        return

    with tarfile.open(archive, "r:gz") as tf:
        try:
            tf.extractall(output_dir, filter="data")
        except TypeError:
            # Python < 3.12
            root = output_dir.resolve()

            for member in tf.getmembers():
                target = (output_dir / member.name).resolve()

                if root not in target.parents and target != root:
                    raise ValueError(f"Unsafe path in archive {archive}: {member.name}")

            tf.extractall(output_dir)

    marker.touch()


def extract_archive_directory(path: str | Path, workers: int = 10) -> Path:
    """Extract one downloaded archive directory idempotently.

    Baseline archives may be extracted concurrently. Incremental archives are
    always applied sequentially in filename-date order.
    """
    path = Path(path)

    archives = sorted(path.glob("*.tar.gz"), key=_archive_date)

    if not archives:
        raise FileNotFoundError(f"No .tar.gz archives found in {path}")

    baseline = [p for p in archives if "baseline" in p.name]

    incremental = [p for p in archives if "baseline" not in p.name]

    if baseline:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(
                tqdm(
                    pool.map(lambda p: _safe_extract(p, path), baseline),
                    total=len(baseline),
                    desc=(f"extract {path.name} baseline"),
                    unit="archive",
                )
            )

    for archive in tqdm(incremental, desc=(f"extract {path.name} incremental"), unit="archive"):
        _safe_extract(archive, path)

    complete = path / "EXTRACT.COMPLETE"
    complete.touch()

    return complete


def extract_pmc_ftp(data_dir: str | Path | None = None, *, workers: int = 10) -> Path:
    """Extract downloaded OA bulk and author-manuscript archives."""
    pmc_root = _pmc_root(data_dir)

    directories = [pmc_root / "oa_bulk" / folder for folder in OA_FOLDERS]

    directories.append(pmc_root / "author_manuscripts")

    for directory in directories:
        extract_archive_directory(directory, workers=workers)

    return pmc_root


def _license_map(pmc_root: Path) -> dict[str, str | None]:
    filename = pmc_root / "oa_file_list.csv"

    if not filename.exists():
        return {}

    df = pd.read_csv(filename).rename(columns={"Accession ID": "pmcid", "License": "license_code"})

    if "pmcid" not in df.columns:
        return {}

    license_col = "license_code" if "license_code" in df.columns else None

    if license_col is None:
        return {str(pmcid): None for pmcid in df["pmcid"].dropna()}

    return {
        str(row.pmcid): (None if pd.isna(row.license_code) else str(row.license_code))
        for row in df[["pmcid", "license_code"]].itertuples(index=False)
        if not pd.isna(row.pmcid)
    }


def _iter_xml_files(directory: Path) -> Iterable[Path]:
    yield from directory.glob("*/*.xml")


def _backfill_directory(
    conn, directory: Path, *, is_manuscript: bool, licenses: dict[str, str | None], batch_size: int
) -> int:
    from biomed_article_converter import is_abstract_only

    from document_tools.clients.pmc import add_documents_to_db, get_documents_from_db

    files = list(_iter_xml_files(directory))

    if not files:
        return 0

    pmcids = [p.stem.upper() for p in files]

    existing = {r["pmcid"] for r in get_documents_from_db(conn, pmcids)}

    pending = [p for p in files if p.stem.upper() not in existing]

    inserted = 0
    batch: list[PMCDocumentInput] = []

    for filename in tqdm(pending, desc=f"backfill {directory.name}", unit="article"):
        xml = filename.read_text()

        if is_abstract_only(xml, source_type="pmc"):
            continue

        pmcid = filename.stem.upper()

        batch.append(
            PMCDocumentInput(
                {
                    "pmcid": pmcid,
                    "version": None,
                    "is_historical_ocr": False,
                    "is_manuscript": is_manuscript,
                    "is_pmc_openaccess": (pmcid in licenses if is_manuscript else True),
                    "license_code": (licenses.get(pmcid)),
                    "xml": xml,
                    "md": None,
                    "text": None,
                }
            )
        )

        if len(batch) >= batch_size:
            add_documents_to_db(conn, batch)

            conn.commit()

            inserted += len(batch)
            batch.clear()

    if batch:
        add_documents_to_db(conn, batch)

        conn.commit()
        inserted += len(batch)

    return inserted


def backfill_pmc_ftp(data_dir: str | Path | None = None, *, batch_size: int = 1000) -> int:
    """Explicitly backfill all extracted PMC XML files into PostgreSQL."""
    from document_tools.db import connect

    pmc_root = _pmc_root(data_dir)
    licenses = _license_map(pmc_root)

    conn = connect()

    try:
        total = 0

        for folder in OA_FOLDERS:
            total += _backfill_directory(
                conn,
                (pmc_root / "oa_bulk" / folder),
                is_manuscript=False,
                licenses=licenses,
                batch_size=batch_size,
            )

        total += _backfill_directory(
            conn,
            pmc_root / "author_manuscripts",
            is_manuscript=True,
            licenses=licenses,
            batch_size=batch_size,
        )

        return total
    finally:
        conn.close()


def setup_pmc_ftp(
    data_dir: str | Path | None = None, *, workers: int = 10, include_historical_ocr: bool = False
) -> Path:
    """Download and extract the optional PMC filesystem cache.

    This intentionally does not backfill PostgreSQL.
    """
    download_pmc_ftp(data_dir, include_historical_ocr=include_historical_ocr)

    return extract_pmc_ftp(data_dir, workers=workers)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("command", choices=("download", "extract", "all", "backfill"))

    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help=("Override DOCUMENT_TOOLS_CACHE_DATA_DIR for this invocation"),
    )

    parser.add_argument("--workers", type=int, default=10)

    parser.add_argument("--batch-size", type=int, default=1000)

    parser.add_argument(
        "--historical-ocr", action="store_true", help=("Also download the historical-OCR archives")
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.command == "download":
        download_pmc_ftp(args.data_dir, include_historical_ocr=(args.historical_ocr))

    elif args.command == "extract":
        extract_pmc_ftp(args.data_dir, workers=args.workers)

    elif args.command == "all":
        setup_pmc_ftp(
            args.data_dir, workers=args.workers, include_historical_ocr=(args.historical_ocr)
        )

    elif args.command == "backfill":
        count = backfill_pmc_ftp(args.data_dir, batch_size=args.batch_size)

        print(f"Backfilled {count:,} PMC documents")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
