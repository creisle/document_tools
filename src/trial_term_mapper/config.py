import argparse
import json
import os
from pathlib import Path

from platformdirs import user_cache_path

ENTITY_TYPES = ("disease", "therapy")


def cache_dir(base_dir=None):
    configured = base_dir if base_dir is not None else os.getenv("TRIAL_TERM_MAPPER_CACHE_DIR")
    return (
        Path(configured).expanduser()
        if configured
        else user_cache_path("trial_term_mapper", appauthor=False)
    )


def _paths_for(entity_type, base_dir=None):
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"Invalid entity_type: {entity_type}")
    base = cache_dir(base_dir)
    return str(base / f"{entity_type}.usearch"), str(base / f"{entity_type}_metadata.parquet")


def configured_settings(base_dir=None, model_name=None, url=None, username=None):
    from .gkb import DEFAULT_URL
    from .mapper import MODEL_NAME

    model_name = model_name if model_name is not None else MODEL_NAME
    base = cache_dir(base_dir).resolve()
    stores = {}
    for entity_type in ENTITY_TYPES:
        index_path, metadata_path = _paths_for(entity_type, base)
        stores[entity_type] = {
            "index": index_path,
            "metadata": metadata_path,
            "manifest": index_path + ".json",
            "terms": str(base / f"{entity_type}_terms.csv"),
        }

    hf_home = Path(
        os.getenv("HF_HOME") or Path(os.getenv("XDG_CACHE_HOME", "~/.cache")) / "huggingface"
    ).expanduser()
    hub_cache = os.getenv("HF_HUB_CACHE") or os.getenv("HUGGINGFACE_HUB_CACHE") or hf_home / "hub"
    model_cache = os.getenv("TRANSFORMERS_CACHE") or hub_cache
    return {
        "model": model_name,
        "graphkb": {
            "url": url if url is not None else os.getenv("GRAPHKB_URL") or DEFAULT_URL,
            "username": username if username is not None else os.getenv("GRAPHKB_USER"),
        },
        "cache_directory": str(base),
        "cache_paths": {
            "entities": stores,
            "graphkb_requests": str(base / "graphkb_requests.sqlite"),
            "model_downloads": str(Path(model_cache).expanduser().resolve()),
        },
    }


def print_settings(base_dir=None, model_name=None, url=None, username=None):
    print(json.dumps(configured_settings(base_dir, model_name, url, username), indent=2))


def main():
    parser = argparse.ArgumentParser(description="Print configured settings and cache paths")
    parser.add_argument("--base-dir")
    parser.add_argument("--model")
    parser.add_argument("--url")
    parser.add_argument("--username")
    args = parser.parse_args()
    print_settings(args.base_dir, args.model, args.url, args.username)


if __name__ == "__main__":
    main()
