import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("usearch")

from trial_term_mapper.config import _paths_for, cache_dir
from trial_term_mapper.mapper import SapBERTMapper, load_terms


class TinyMapper(SapBERTMapper):
    """Use real USearch and parquet, without downloading an embedding model."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.encoded = []

    def _load_model(self):
        self.model = SimpleNamespace(config=SimpleNamespace(hidden_size=3))

    def encode(self, texts, **kwargs):
        self.encoded.extend(texts)
        vectors = np.array(
            [[len(text), sum(text.encode()) % 31, 1] for text in texts], dtype=np.float32
        )
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


def write_terms(tmp_path, names):
    path = tmp_path / "terms.csv"
    pd.DataFrame(
        [("DOID", str(i), name, name) for i, name in names],
        columns=["ontology", "concept_id", "preferred_name", "synonym"],
    ).to_csv(path, index=False)
    return path


def test_sync_deletes_vectors_and_only_embeds_new_terms(tmp_path):
    mapper = TinyMapper()
    mapper.sync("disease", write_terms(tmp_path, [(1, "alpha"), (2, "beta")]), base_dir=tmp_path)
    retained_id = int(mapper.metadata.loc[mapper.metadata.synonym.eq("beta"), "row_id"].iloc[0])
    mapper.encoded.clear()
    mapper.sync("disease", write_terms(tmp_path, [(2, "beta"), (3, "gamma")]), base_dir=tmp_path)
    assert mapper.encoded == ["gamma"]
    assert set(mapper.index.keys) == {retained_id, 2}
    assert "active" not in mapper.metadata
    restored = TinyMapper()
    restored.load("disease", base_dir=tmp_path)
    assert set(restored.metadata.synonym) == {"beta", "gamma"}
    assert all(row["matched_synonym"] != "alpha" for row in restored.search("alpha"))
    restored.encoded.clear()
    restored.sync("disease", tmp_path / "terms.csv", base_dir=tmp_path)
    assert restored.encoded == []


def test_next_id_survives_empty_snapshot_and_restart(tmp_path):
    mapper = TinyMapper()
    mapper.sync("disease", write_terms(tmp_path, [(1, "alpha"), (2, "beta")]), base_dir=tmp_path)
    mapper.sync("disease", write_terms(tmp_path, []), base_dir=tmp_path)
    assert len(mapper.index) == 0
    assert mapper.search("anything") == []
    mapper = TinyMapper()
    mapper.sync("disease", write_terms(tmp_path, [(3, "gamma")]), base_dir=tmp_path)
    assert list(mapper.index.keys) == [2]
    assert mapper.next_row_id == 3


def test_preferred_name_updates_existing_synonym_without_reencoding(tmp_path):
    terms = tmp_path / "terms.csv"

    def snapshot(preferred):
        pd.DataFrame(
            [("DOID", "1", preferred, "shared synonym")],
            columns=["ontology", "concept_id", "preferred_name", "synonym"],
        ).to_csv(terms, index=False)

    mapper = TinyMapper()
    snapshot("old preferred")
    mapper.sync("disease", terms, base_dir=tmp_path)
    shared_id = int(
        mapper.metadata.loc[mapper.metadata.synonym.eq("shared synonym"), "row_id"].iloc[0]
    )
    mapper.encoded.clear()
    snapshot("new preferred")
    mapper.sync("disease", terms, base_dir=tmp_path)
    assert mapper.encoded == ["new preferred"]
    row = mapper.metadata.loc[mapper.metadata.synonym.eq("shared synonym")].iloc[0]
    assert row.row_id == shared_id
    assert row.preferred_name == "new preferred"
    assert "old preferred" not in set(mapper.metadata.synonym)


def test_model_mismatch_requires_rebuild(tmp_path):
    terms = write_terms(tmp_path, [(1, "alpha")])
    TinyMapper().sync("disease", terms, base_dir=tmp_path)
    changed = TinyMapper(model_name="different-model")
    with pytest.raises(ValueError, match="configuration changed"):
        changed.sync("disease", terms, base_dir=tmp_path)
    changed.sync("disease", terms, rebuild=True, base_dir=tmp_path)
    TinyMapper(model_name="different-model").load("disease", base_dir=tmp_path)


def test_corrupt_snapshot_is_rejected(tmp_path):
    paths = _paths_for("disease", tmp_path)
    TinyMapper().sync("disease", write_terms(tmp_path, [(1, "alpha")]), base_dir=tmp_path)
    df = pd.read_parquet(paths[1])
    df["row_id"] = 42
    df.to_parquet(paths[1], index=False)
    with pytest.raises(ValueError, match="incomplete or corrupt"):
        TinyMapper().load("disease", base_dir=tmp_path)


def test_encoder_failure_preserves_saved_index(tmp_path, monkeypatch):
    mapper = TinyMapper()
    mapper.sync("disease", write_terms(tmp_path, [(1, "alpha")]), base_dir=tmp_path)

    def fail(*args, **kwargs):
        raise RuntimeError("encoder failed")

    monkeypatch.setattr(mapper, "encode", fail)
    with pytest.raises(RuntimeError, match="encoder failed"):
        mapper.sync("disease", write_terms(tmp_path, [(2, "beta")]), base_dir=tmp_path)
    restored = TinyMapper()
    restored.load("disease", base_dir=tmp_path)
    assert list(restored.metadata.synonym) == ["alpha"]


def test_legacy_inactive_terms_are_removed_and_reappearing_terms_reencoded(tmp_path):
    paths = _paths_for("disease", tmp_path)
    mapper = TinyMapper()
    mapper.sync("disease", write_terms(tmp_path, [(1, "alpha"), (2, "beta")]), base_dir=tmp_path)
    df = mapper.metadata.copy()
    df["active"] = [False, True]
    df.to_parquet(paths[1], index=False)
    from pathlib import Path

    Path(paths[0] + ".json").unlink()
    mapper.encoded.clear()
    mapper.sync("disease", tmp_path / "terms.csv", base_dir=tmp_path)
    assert mapper.encoded == ["alpha"]
    assert set(mapper.index.keys) == {1, 2}
    assert "active" not in mapper.metadata


def test_cache_paths_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAL_TERM_MAPPER_CACHE_DIR", str(tmp_path / "env"))
    assert cache_dir() == tmp_path / "env"
    assert cache_dir(tmp_path / "explicit") == tmp_path / "explicit"
    monkeypatch.delenv("TRIAL_TERM_MAPPER_CACHE_DIR")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert cache_dir() == tmp_path / "xdg" / "trial_term_mapper"
    with pytest.raises(ValueError, match="Invalid entity_type"):
        _paths_for("invalid")


def test_load_terms_preserves_leading_zeros(tmp_path):
    terms = write_terms(tmp_path, [("001", "alpha")])
    assert load_terms(terms).concept_id.tolist() == ["001"]


def test_empty_build(tmp_path):
    mapper = TinyMapper()
    paths = _paths_for("disease", tmp_path)
    mapper.sync("disease", write_terms(tmp_path, []), base_dir=tmp_path)
    mapper.load("disease", base_dir=tmp_path)
    assert len(mapper.index) == 0
    assert json.loads(open(paths[0] + ".json").read())["next_row_id"] == 0


def test_lazy_model_initialization_preserves_loaded_store(tmp_path, monkeypatch):
    import sys

    class Model:
        config = SimpleNamespace(hidden_size=3)

        def to(self, device):
            return self

        def eval(self):
            return self

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: False), backends=SimpleNamespace()
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            AutoModel=SimpleNamespace(from_pretrained=lambda name: Model()),
            AutoTokenizer=SimpleNamespace(from_pretrained=lambda name: object()),
        ),
    )

    class LazyMapper(TinyMapper):
        _load_model = SapBERTMapper._load_model

        def encode(self, texts, **kwargs):
            self._load_model()
            return super().encode(texts, **kwargs)

    TinyMapper().sync("disease", write_terms(tmp_path, [(1, "alpha")]), base_dir=tmp_path)
    mapper = LazyMapper()
    mapper.sync("disease", write_terms(tmp_path, [(1, "alpha"), (2, "beta")]), base_dir=tmp_path)
    assert mapper.encoded == ["beta"]
    assert len(mapper.index) == 2
    assert len(mapper.metadata) == 2


def test_entity_api_uses_cached_exports_and_environment_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAL_TERM_MAPPER_CACHE_DIR", str(tmp_path))
    write_terms(tmp_path, [(1, "alpha")]).rename(tmp_path / "disease_terms.csv")
    mapper = TinyMapper()
    mapper.sync("disease")
    restored = TinyMapper()
    restored.load("disease")
    assert restored.metadata.synonym.tolist() == ["alpha"]
    mapper.sync("therapy", terms_path=write_terms(tmp_path, [(2, "beta")]))
    restored.load("therapy")
    assert restored.metadata.synonym.tolist() == ["beta"]
    restored.load("disease")
    assert restored.metadata.synonym.tolist() == ["alpha"]


def test_entity_api_rejects_invalid_entity_before_encoding(tmp_path):
    mapper = TinyMapper()
    with pytest.raises(ValueError, match="Invalid entity_type"):
        mapper.load("invalid", base_dir=tmp_path)
    with pytest.raises(ValueError, match="Invalid entity_type"):
        mapper.sync("invalid", base_dir=tmp_path)
    assert mapper.encoded == []
