import json
import subprocess
import sys

import pytest

pytest.importorskip("platformdirs")
pytest.importorskip("pyarrow")
pytest.importorskip("tqdm")
pytest.importorskip("usearch")

from trial_term_mapper import cli
from trial_term_mapper.config import configured_settings, print_settings


def test_settings_show_cache_paths_without_password(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRIAL_TERM_MAPPER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("GRAPHKB_USER", "test-user")
    monkeypatch.setenv("GRAPHKB_PASS", "secret-test-password")
    monkeypatch.setenv("GRAPHKB_URL", "https://test.example/api")
    monkeypatch.setenv("TRANSFORMERS_CACHE", str(tmp_path / "models"))
    settings = configured_settings()
    assert settings["cache_directory"] == str(tmp_path / "cache")
    assert settings["graphkb"] == {"url": "https://test.example/api", "username": "test-user"}
    assert settings["cache_paths"]["entities"]["disease"]["terms"] == str(
        tmp_path / "cache" / "disease_terms.csv"
    )
    assert settings["cache_paths"]["model_downloads"] == str(tmp_path / "models")
    print_settings()
    output = capsys.readouterr().out
    assert json.loads(output) == settings
    assert "secret-test-password" not in output
    assert "password" not in output.lower()
    assert not (tmp_path / "cache").exists()


def test_settings_cli_overrides_environment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRIAL_TERM_MAPPER_CACHE_DIR", str(tmp_path / "env"))
    monkeypatch.setattr(
        "sys.argv", ["trial-term-mapper", "settings", "--base-dir", str(tmp_path / "explicit")]
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["cache_directory"] == str(tmp_path / "explicit")
    assert not (tmp_path / "explicit").exists()


def test_config_module_runs_without_import_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "src")
    result = subprocess.run(
        [sys.executable, "-m", "trial_term_mapper.config", "--base-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert json.loads(result.stdout)["cache_directory"] == str(tmp_path)
