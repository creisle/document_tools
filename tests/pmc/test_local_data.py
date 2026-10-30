from __future__ import annotations

import shutil
from pathlib import Path

from document_tools.clients.pmc import get_local_author_xml, get_local_oa_xml

DATA = Path(__file__).parent.parent / "data" / "api"


def _install_fixture(root: Path, relative_dir: Path) -> str:
    xml = DATA / "pmc_PMC8279135.xml"
    target = root / relative_dir / "PMC8279135.xml"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(xml, target)
    return xml.read_text()


def test_get_local_oa_xml_reads_prepopulated_real_pmc_xml(tmp_path):
    expected = _install_fixture(tmp_path, Path("pmc/oa_bulk/oa_comm/PMC008279135"))

    observed = get_local_oa_xml("PMC8279135", base_data_folder=str(tmp_path))

    assert observed == expected
    assert "<article" in observed


def test_get_local_author_xml_reads_prepopulated_real_pmc_xml(tmp_path):
    expected = _install_fixture(tmp_path, Path("pmc/author_manuscripts/PMC008279135"))

    observed = get_local_author_xml("PMC8279135", base_data_folder=str(tmp_path))

    assert observed == expected


def test_get_local_oa_xml_returns_none_when_file_is_missing(tmp_path):
    observed = get_local_oa_xml("PMC8279135", base_data_folder=str(tmp_path))

    assert observed is None


def test_get_local_author_xml_returns_none_when_file_is_missing(tmp_path):
    observed = get_local_author_xml("PMC8279135", base_data_folder=str(tmp_path))

    assert observed is None
