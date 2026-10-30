import hashlib
import json
import os
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
from filelock import FileLock
from tqdm.auto import tqdm
from usearch.index import Index

from .config import _paths_for, cache_dir

MODEL_NAME = "cambridgeltl/SapBERT-from-PubMedBERT-fulltext"
REQUIRED_COLUMNS = {"concept_id", "ontology", "preferred_name", "synonym"}


def file_digest(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class NpEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, set):
            return list(obj)
        if isinstance(obj, pd.arrays.ArrowStringArray):
            return obj.tolist()
        try:
            if np.isnan(obj):
                return None
        except TypeError:
            pass
        try:
            return obj.to_json()
        except AttributeError:
            pass
        try:
            return dict(obj)
        except TypeError:
            pass
        if hasattr(obj, "__dict__"):
            return obj.__dict__
        return super().default(obj)


def term_hash(ontology, concept_id, synonym):
    value = f"{ontology}\t{concept_id}\t{synonym}".strip().lower()
    return hashlib.sha256(value.encode()).hexdigest()


def load_terms(path):
    df = pd.read_csv(path, dtype=str).fillna("")
    missing = REQUIRED_COLUMNS - set(df.columns)
    if missing:
        raise ValueError(f"Missing columns: {sorted(missing)}")

    synonyms = df[df["synonym"].str.strip().ne("")].copy()
    preferred_names = (
        df[df["preferred_name"].str.strip().ne("")][["concept_id", "ontology", "preferred_name"]]
        .drop_duplicates()
        .copy()
    )
    preferred_names["synonym"] = preferred_names["preferred_name"]
    df = pd.concat([synonyms, preferred_names], ignore_index=True)
    df["term_hash"] = [
        term_hash(o, c, s) for o, c, s in zip(df.ontology, df.concept_id, df.synonym)
    ]
    return df.drop_duplicates("term_hash").reset_index(drop=True)


class SapBERTMapper:
    def __init__(self, model_name=MODEL_NAME, max_length=64):
        self.model_name = model_name
        self.max_length = max_length
        self.next_row_id = 0
        self.tokenizer = None
        self.model = None
        self.index = None
        self.metadata = None
        self.device = None

    def _load_model(self):
        if self.model is not None:
            return
        import torch
        from transformers import AutoModel, AutoTokenizer

        model_name = self.model_name
        if torch.cuda.is_available():
            self.device = "cuda"
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            self.device = "mps"
        else:
            self.device = "cpu"
        print(f"Using device: {self.device}")
        self.tokenizer = AutoTokenizer.from_pretrained(model_name)
        self.model = AutoModel.from_pretrained(model_name).to(self.device).eval()

    def encode(self, texts, batch_size=128, max_length=None, show_progress=False):
        import torch

        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self._load_model()
        if not texts:
            return np.empty((0, self.model.config.hidden_size), dtype=np.float32)
        with torch.inference_mode():
            return self._encode(texts, batch_size, max_length, show_progress)

    def _encode(self, texts, batch_size, max_length, show_progress):
        import torch

        vectors = []
        progress = tqdm(
            total=len(texts),
            desc="Encoding",
            unit="term",
            unit_scale=True,
            disable=not show_progress,
        )
        try:
            for start in range(0, len(texts), batch_size):
                batch = texts[start : start + batch_size]
                tokens = self.tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=max_length or self.max_length,
                    return_tensors="pt",
                )
                tokens = {key: value.to(self.device) for key, value in tokens.items()}
                embeddings = self.model(**tokens).last_hidden_state[:, 0]
                embeddings = torch.nn.functional.normalize(embeddings, p=2, dim=1)
                vectors.append(embeddings.cpu().numpy().astype(np.float32))
                progress.update(len(batch))
        finally:
            progress.close()
        return np.vstack(vectors)

    def create_index(self, ndim):
        return Index(
            ndim=ndim,
            metric="cos",
            dtype="f32",
            connectivity=32,
            expansion_add=128,
            expansion_search=128,
        )

    def _build(self, terms_path, index_path, metadata_path, batch_size=128):
        df = load_terms(terms_path)
        if df.empty:
            self._load_model()
            embeddings = np.empty((0, self.model.config.hidden_size), dtype=np.float32)
        else:
            embeddings = self.encode(df.synonym.tolist(), batch_size=batch_size, show_progress=True)

        df["row_id"] = np.arange(len(df), dtype=np.uint64)
        self.index = self.create_index(embeddings.shape[1])
        if len(df):
            self.index.add(df.row_id.to_numpy(np.uint64), embeddings)
        self.metadata = df
        self.next_row_id = len(df)
        self._save(index_path, metadata_path)

    def load(self, entity_type, base_dir=None):
        """Load a disease or therapy index from the configured cache directory."""
        index_path, metadata_path = _paths_for(entity_type, base_dir)
        with FileLock(str(index_path) + ".lock"):
            self._load(index_path, metadata_path)

    def _load(self, index_path, metadata_path):
        manifest_path = Path(str(index_path) + ".json")
        manifest = None
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text())
            expected = {
                "model": self.model_name,
                "max_length": self.max_length,
                "term_hash_version": 1,
            }
            if any(manifest.get(key) != value for key, value in expected.items()):
                raise ValueError("Index configuration changed; full rebuild required (--rebuild)")
            if manifest.get("format_version") != 1:
                raise ValueError("Unsupported index format; full rebuild required (--rebuild)")
            for key, path in (("index_sha256", index_path), ("metadata_sha256", metadata_path)):
                if manifest.get(key) != file_digest(path):
                    raise ValueError(
                        "Index snapshot is incomplete or corrupt; rebuild required (--rebuild)"
                    )
        elif self.model_name != MODEL_NAME or self.max_length != 64:
            raise ValueError("Legacy index has no model provenance; rebuild required (--rebuild)")

        self.index = Index.restore(str(index_path))
        self.metadata = pd.read_parquet(metadata_path)
        ids = self.metadata.row_id.to_numpy(np.uint64)
        if len(self.index) != len(ids) or len(set(ids)) != len(ids):
            raise ValueError("Vector index and metadata row counts or keys differ")
        if set(map(int, self.index.keys)) != set(map(int, ids)):
            raise ValueError("Vector index and metadata keys differ")
        if manifest and manifest["embedding_dim"] != self.index.ndim:
            raise ValueError("Embedding dimension differs from manifest")

        minimum_next_id = int(ids.max()) + 1 if len(ids) else 0
        self.next_row_id = manifest["next_row_id"] if manifest else minimum_next_id
        if self.next_row_id < minimum_next_id:
            raise ValueError("Invalid next_row_id in manifest")

    def _save(self, index_path, metadata_path):
        index_path, metadata_path = Path(index_path), Path(metadata_path)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path = Path(str(index_path) + ".json")

        # Stage all files before replacing; checksums detect an interrupted publication.
        staged = []
        try:
            for path in (index_path, metadata_path, manifest_path):
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                    staged.append(Path(handle.name))
            self.index.save(str(staged[0]))
            self.metadata.to_parquet(staged[1], index=False)
            manifest = {
                "format_version": 1,
                "model": self.model_name,
                "max_length": self.max_length,
                "embedding_dim": self.index.ndim,
                "term_hash_version": 1,
                "next_row_id": self.next_row_id,
                "index_sha256": file_digest(staged[0]),
                "metadata_sha256": file_digest(staged[1]),
            }
            staged[2].write_text(json.dumps(manifest, indent=2) + "\n")
            for source, destination in zip(staged, (index_path, metadata_path, manifest_path)):
                os.replace(source, destination)
        finally:
            for path in staged:
                path.unlink(missing_ok=True)
        print(f"Saved {len(self.index):,} vectors to {index_path}")

    def _update(self, terms_path, index_path, metadata_path, batch_size=128):
        self._load(index_path, metadata_path)
        current = load_terms(terms_path)
        old = self.metadata.copy()

        # Legacy inactive rows must be removed even if their terms have reappeared.
        active = old["active"].astype(bool) if "active" in old else pd.Series(True, index=old.index)
        keep = active & old.term_hash.isin(current.term_hash)
        removed_ids = old.loc[~keep, "row_id"].to_numpy(np.uint64)
        old = old.loc[keep].drop(columns="active", errors="ignore").copy()
        added = current.loc[~current.term_hash.isin(old.term_hash)].copy()
        names = current.set_index("term_hash").preferred_name
        old["preferred_name"] = old.term_hash.map(names)

        # Encode before mutating the in-memory index, so encoder errors preserve the old snapshot.
        if len(added):
            embeddings = self.encode(
                added.synonym.tolist(), batch_size=batch_size, show_progress=True
            )
            if embeddings.shape[1] != self.index.ndim:
                raise ValueError("Embedding dimension changed; full rebuild required (--rebuild)")

        for row_id in removed_ids:
            self.index.remove(int(row_id))
        if len(added):
            added["row_id"] = np.arange(
                self.next_row_id, self.next_row_id + len(added), dtype=np.uint64
            )
            self.index.add(added.row_id.to_numpy(np.uint64), embeddings)
            self.next_row_id += len(added)
            old = pd.concat([old, added], ignore_index=True)

        self.metadata = old.reset_index(drop=True)
        print(f"New terms: {len(added):,}; removed vectors: {len(removed_ids):,}")
        self._save(index_path, metadata_path)

    def sync(self, entity_type, terms_path=None, base_dir=None, *, batch_size=128, rebuild=False):
        """Sync an entity index from a CSV or the cached GraphKB export."""
        index_path, metadata_path = _paths_for(entity_type, base_dir)
        if terms_path is None:
            terms_path = cache_dir(base_dir) / f"{entity_type}_terms.csv"
        Path(index_path).parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(index_path) + ".lock"):
            index_exists = Path(index_path).is_file()
            metadata_exists = Path(metadata_path).is_file()
            if rebuild:
                return self._build(terms_path, index_path, metadata_path, batch_size)
            if index_exists != metadata_exists:
                raise RuntimeError(
                    "Index and metadata must both exist or both be absent; use --rebuild"
                )
            if index_exists:
                return self._update(terms_path, index_path, metadata_path, batch_size)
            return self._build(terms_path, index_path, metadata_path, batch_size)

    def search_index(self, text, index, metadata, top_k=10, min_similarity=None):
        if top_k < 1:
            raise ValueError("top_k must be positive")
        if min_similarity is not None and not -1 <= min_similarity <= 1:
            raise ValueError("min_similarity must be between -1 and 1")
        if not text.strip():
            raise ValueError("text cannot be empty")
        if not len(index):
            return []

        query = self.encode([text])[0]
        search_k = min(top_k * 20, len(index))
        # Expand if many synonyms of the same concepts consume the candidate set.
        while True:
            matches = index.search(query, search_k)
            candidates = metadata.set_index("row_id", drop=False).loc[list(matches.keys)]
            if "active" in candidates:
                candidates = candidates.loc[candidates.active]
            if len(candidates[["ontology", "concept_id"]].drop_duplicates()) >= top_k:
                break
            if search_k == len(index):
                break
            search_k = min(search_k * 2, len(index))

        if metadata.index.name != "row_id":
            metadata = metadata.set_index("row_id", drop=False)
        results = []
        seen = set()
        for match in matches:
            row_id = int(match.key)
            if row_id not in metadata.index:
                continue
            row = metadata.loc[row_id]
            if "active" in row and not bool(row["active"]):
                continue
            concept = (row["ontology"], row["concept_id"])
            if concept in seen:
                continue
            seen.add(concept)
            similarity = 1 - float(match.distance)
            if min_similarity is not None and similarity < min_similarity:
                continue
            results.append(
                {
                    "concept_id": row["concept_id"],
                    "ontology": row["ontology"],
                    "preferred_name": row["preferred_name"],
                    "matched_synonym": row["synonym"],
                    "similarity": similarity,
                }
            )
            if len(results) == top_k:
                break
        return results

    def search(self, text, top_k=10, min_similarity=None):
        if self.index is None:
            raise RuntimeError("Load an index first")
        return self.search_index(text, self.index, self.metadata, top_k, min_similarity)
