"""Extract reported and derived ClinicalTrials.gov condition/drug terms.

Only direct reported conditions, DRUG interventions, and MeSH terms in the
corresponding derived browse module are used. Ontology ancestors are excluded.
"""

from __future__ import annotations


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _terms(values: list[dict]) -> list[dict[str, str | None]]:
    """Deduplicate on (source, name) without changing original term spelling."""
    by_key: dict[tuple[str, str], dict[str, str | None]] = {}
    for value in values:
        key = (value["source"], value["name"])
        if key not in by_key or (by_key[key]["mesh_id"] is None and value["mesh_id"]):
            by_key[key] = value
    return list(by_key.values())


def extract_trial_conditions(trial: dict) -> list[dict[str, str | None]]:
    """Extract only explicitly reported conditions and direct derived MeSH matches."""
    results = []
    reported = trial.get("protocolSection", {}).get("conditionsModule", {})
    for value in reported.get("conditions", []) or []:
        if name := _clean(value):
            results.append({"name": name, "source": "reported", "mesh_id": None})
    derived = trial.get("derivedSection", {}).get("conditionBrowseModule", {})
    for value in derived.get("meshes", []) or []:
        if isinstance(value, dict) and (name := _clean(value.get("term"))):
            results.append(
                {"name": name, "source": "derived", "mesh_id": _clean(value.get("id"))}
            )
    return _terms(results)


def extract_trial_drugs(trial: dict) -> list[dict[str, str | None]]:
    """Extract reported DRUG interventions and direct derived intervention MeSH terms."""
    results = []
    arms = trial.get("protocolSection", {}).get("armsInterventionsModule", {})
    for value in arms.get("interventions", []) or []:
        if not isinstance(value, dict) or str(value.get("type", "")).upper() != "DRUG":
            continue
        if name := _clean(value.get("name")):
            results.append({"name": name, "source": "reported", "mesh_id": None})
    derived = trial.get("derivedSection", {}).get("interventionBrowseModule", {})
    for value in derived.get("meshes", []) or []:
        if isinstance(value, dict) and (name := _clean(value.get("term"))):
            results.append(
                {"name": name, "source": "derived", "mesh_id": _clean(value.get("id"))}
            )
    return _terms(results)
