import json

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("tqdm")
pytest.importorskip("usearch")

from tests.trial_term_mapper.test_mapper import TinyMapper, write_terms
from trial_term_mapper import cli, gkb


def test_refresh_cli_passes_options(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gkb, "refresh", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial-term-mapper",
            "refresh",
            "--base-dir",
            str(tmp_path),
            "--rebuild",
            "--entity-types",
            "disease",
            "--batch-size",
            "16",
        ],
    )
    cli.main()
    assert calls[0][0][0] == ["disease"]
    assert calls[0][0][1] == tmp_path
    assert calls[0][0][-2:] == (16, True)


def test_search_cli_preserves_duplicate_queries_and_metadata(tmp_path, monkeypatch):
    TinyMapper().sync("disease", write_terms(tmp_path, [(1, "alpha")]), base_dir=tmp_path)
    inputs, outputs = tmp_path / "queries.jsonl", tmp_path / "results.jsonl"
    inputs.write_text(
        "\n".join(json.dumps({"term": "alpha", "entity_type": "disease", "id": i}) for i in [1, 2])
        + "\n"
    )
    monkeypatch.setattr(cli, "SapBERTMapper", TinyMapper)
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial-term-mapper",
            "search",
            "--base-dir",
            str(tmp_path),
            "--text",
            str(inputs),
            "--output",
            str(outputs),
        ],
    )
    cli.main()
    results = [json.loads(line) for line in outputs.read_text().splitlines()]
    assert [row["id"] for row in results] == [1, 2]
    assert all(row["matches"][0]["concept_id"] == "1" for row in results)


def test_cli_commands_forward_explicit_credentials(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(gkb, "export_terms", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(gkb, "refresh", lambda *args, **kwargs: calls.append((args, kwargs)))
    options = [
        "--username",
        "cli-user",
        "--password",
        "cli-pass",
        "--url",
        "https://cli.example/api",
    ]
    for command in (["export", "disease"], ["refresh"]):
        monkeypatch.setattr(
            "sys.argv", ["trial-term-mapper", *command, "--base-dir", str(tmp_path), *options]
        )
        cli.main()
    assert calls[0][0][-3:] == ("https://cli.example/api", "cli-user", "cli-pass")
    assert calls[1][0][2:4] == ("https://cli.example/api", "cli-user")
    assert calls[1][1]["password"] == "cli-pass"
    monkeypatch.setattr(
        "sys.argv", ["trial-term-mapper-gkb", "therapy", "--base-dir", str(tmp_path), *options]
    )
    gkb.main()
    assert calls[2][0][-3:] == ("https://cli.example/api", "cli-user", "cli-pass")


def test_sync_cli_resolves_entity_and_cached_terms(tmp_path, monkeypatch):
    write_terms(tmp_path, [(1, "alpha")]).rename(tmp_path / "disease_terms.csv")
    monkeypatch.setattr(cli, "SapBERTMapper", TinyMapper)
    monkeypatch.setattr(
        "sys.argv",
        ["trial-term-mapper", "sync", "--entity-type", "disease", "--base-dir", str(tmp_path)],
    )
    cli.main()
    mapper = TinyMapper()
    mapper.load("disease", base_dir=tmp_path)
    assert mapper.metadata.synonym.tolist() == ["alpha"]
