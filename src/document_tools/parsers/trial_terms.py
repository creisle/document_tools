"""Extract reported, derived, and rule-extracted ClinicalTrials.gov terms.

Only direct MeSH matches are derived; ontology ancestors are excluded.
"""

from __future__ import annotations

import re


# Explicit solid-neoplasm wording, regardless of biomarker requirements or disease stage.
SOLID_TUMOR_PATTERN = re.compile(
    r"(?<!non-)(?<!non )\bsolid[\s-]+"
    r"(?:tumou?rs?|cancers?|neoplasms?|malignanc(?:y|ies))\b",
    re.IGNORECASE,
)
REPORTED_SOLID_TUMOR_PATTERN = SOLID_TUMOR_PATTERN

# A molecular qualifier is removable only when its syntax is recognizable and
# a meaningful disease expression remains. This is not general clinical NER.
_GENE = r"[A-Z][A-Z0-9]{1,14}(?:[-/][A-Z0-9]+)*"
_VARIANT = (
    r"(?:p\.[A-Z]\d+[A-Z*]|[A-Z]\d+[A-Z*]|"
    r"exon\s+\d+\s+(?:deletion|insertion|mutation|del|ins))"
)
_MARKER = (
    r"(?:mutant|mutated|mutation[- ]positive|positive|negative|"
    r"amplified|amplification|overexpressed|overexpression|"
    r"fusion[- ]positive|fusion|rearranged|deficient|deletion[- ]positive|"
    r"deleted|deletion|high|low)"
)
_BIOMARKER = rf"{_GENE}(?:\s+{_VARIANT})?(?:[- ]+){_MARKER}"
# Uppercase gene tokens are required; avoid treating ordinary adjectives as genes.
# The variant-only and +/- forms handle labels such as BRAF V600E melanoma
# and HER2+ breast cancer without requiring a separate modifier word.
_BIOMARKER_PREFIX = re.compile(rf"^(?:{_BIOMARKER}|{_GENE}[+-]|{_GENE}\s+{_VARIANT})\s+")
_BIOMARKER_SUFFIX = re.compile(
    rf"^(?P<disease>.+?)\s+(?i:with|harboring|harbouring|bearing|carrying)\s+"
    rf"{_GENE}(?:\s+{_VARIANT})?\s*(?:[- ]+)?"
    rf"(?i:mutation|mutations|mutant|amplification|fusion|rearrangement|"
    rf"deletion|insertion|expression|positive|negative)$"
    # Keep case-sensitive gene symbols, even when connector words vary in case.
)
_BIOMARKER_BARE_SUFFIX = re.compile(
    rf"^(?P<disease>.+?)\s+(?:{_BIOMARKER}|{_GENE}[+-]|{_GENE}\s+{_VARIANT})$"
)
_MSI_PREFIX = re.compile(r"^(?:MSI[- ]H|TMB[- ]high|HRD[- ]positive)\s+", re.IGNORECASE)
_DISEASE_WORD = re.compile(
    r"\b(?:cancers?|tumou?rs?|neoplasms?|malignanc(?:y|ies)|carcinomas?|"
    r"adenocarcinomas?|melanomas?|sarcomas?|gliomas?|glioblastomas?|"
    r"leukemias?|leukaemias?|lymphomas?|myelomas?|mesotheliomas?|"
    r"neuroblastomas?|cholangiocarcinomas?|hepatomas?|"
    r"NSCLC|SCLC|AML|ALL|CLL|CML|DLBCL|GBM|MDS|HNSCC|HNSC|CRC)\b",
    re.IGNORECASE,
)


# Bare biomarker-defined "metastatic malignancy" is still too nonspecific to
# infer a universal cancer indication. Keep such labels for downstream review.
_GENERIC_DISEASE = re.compile(
    r"^(?:(?:locally advanced|advanced|metastatic|recurrent|unresectable|"
    r"refractory|relapsed|progressive|malignant|or)\s+)*"
    r"(?:cancers?|tumou?rs?|neoplasms?|malignanc(?:y|ies))$",
    re.IGNORECASE,
)


def _without_biomarker(name: str) -> str | None:
    """Remove known molecular qualifiers, never an unrecognized disease phrase."""
    clean = name.strip()
    # Allow common stage modifiers before a leading biomarker.
    stage = re.match(
        r"^((?:(?:locally advanced|advanced|metastatic|recurrent|"
        r"unresectable|refractory|relapsed)\s+)+)",
        clean,
        re.IGNORECASE,
    )
    initial = stage.group(1) if stage else ""
    remainder = clean[len(initial) :]
    changed = False
    while True:
        prefix = _BIOMARKER_PREFIX.match(remainder) or _MSI_PREFIX.match(remainder)
        if not prefix:
            break
        changed = True
        remainder = remainder[prefix.end() :]
    clean = initial + remainder
    suffix = _BIOMARKER_SUFFIX.match(clean) or _BIOMARKER_BARE_SUFFIX.match(clean)
    if suffix:
        changed = True
        clean = suffix.group("disease")
    clean = re.sub(r"\s+", " ", clean.strip(" ,;:-"))
    if not changed or not _DISEASE_WORD.search(clean):
        return None
    if _GENERIC_DISEASE.fullmatch(clean) and not SOLID_TUMOR_PATTERN.search(clean):
        return None
    return clean


def _solid_tumor_hint(text: str | None) -> list[dict[str, str | None]]:
    if isinstance(text, str) and SOLID_TUMOR_PATTERN.search(text):
        return [{"name": "Solid Tumor", "source": "extracted", "mesh_id": None}]
    return []


def extract_title_conditions(title: str | None) -> list[dict[str, str | None]]:
    """Broad-disease retrieval hints from title wording, not eligibility claims."""
    return _solid_tumor_hint(title)


OTHER_HISTOLOGY_PATTERN = re.compile(
    r"\b(?:malignanc(?:y|ies)|cancers?|neoplasms?|tumou?rs?)\s+of\s+"
    r"(?:other|any)\s+histolog(?:y|ies)\b",
    re.IGNORECASE,
)
_CRITERIA_HEADING = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?"
    r"(?:(?:key|major|general|main)[ \t]+)?"
    r"(?P<section>inclusion|exclusion)(?:[ \t]+criteria)?"
    r"(?:\*\*)?[ \t]*(?::[ \t]*(?P<inline>[^\n]*)|$)"
)


def _inclusion_criteria(text: str) -> str:
    """Use labelled inclusion sections, or assume unlabelled text is inclusion.

    If only exclusion headings exist, retain only the unlabelled preamble.
    Unstructured criteria are searched in full to favor initial recall.
    """
    sections = list(_CRITERIA_HEADING.finditer(text))
    if not sections:
        return text
    included = []
    for index, section in enumerate(sections):
        if section.group("section").lower() != "inclusion":
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        included.append((section.group("inline") or "") + "\n" + text[section.end() : end])
    if included:
        return "\n".join(included)
    return text[: sections[0].start()]


def extract_reported_condition_hints(name: str | None) -> list[dict[str, str | None]]:
    """Extract a disease label after conservative molecular-qualifier removal.

    Never replace the original reported condition or infer disease from a
    biomarker-only phrase. An explicit broad solid-neoplasm phrase is canonical.
    """
    if not isinstance(name, str):
        return []
    stripped = _without_biomarker(name)
    if SOLID_TUMOR_PATTERN.search(stripped or name):
        return _solid_tumor_hint(stripped or name)
    if stripped and stripped.casefold() != name.strip().casefold():
        return [{"name": stripped, "source": "extracted", "mesh_id": None}]
    return []


def extract_eligibility_conditions(criteria: str | None) -> list[dict[str, str | None]]:
    """Extract broad eligibility hints for candidate retrieval, not eligibility decisions."""
    if not isinstance(criteria, str):
        return []
    inclusion = _inclusion_criteria(criteria)
    results = []
    results.extend(_solid_tumor_hint(inclusion))
    if OTHER_HISTOLOGY_PATTERN.search(inclusion):
        # Do not claim solid-tumour eligibility for an open, potentially
        # biomarker-restricted cohort of otherwise unspecified histology.
        results.append({"name": "Malignant Neoplasm", "source": "extracted", "mesh_id": None})
    return results


def extract_eligibility_from_markdown(document: str | None) -> str | None:
    """Recover the eligibility section of documents created by build_trial_document."""
    if not isinstance(document, str):
        return None
    header = re.search(r"(?m)^## Eligibility Criteria[ \t]*$", document)
    if not header:
        return None
    remaining = document[header.end() :]
    end = re.search(r"(?m)^## (?:Locations|Conditions|Interventions|Arms)[ \t]*$", remaining)
    return remaining[: end.start()] if end else remaining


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
    """Extract reported, derived MeSH, and rule-based condition hints."""
    results = []
    reported_hints = []
    reported = trial.get("protocolSection", {}).get("conditionsModule", {})
    for value in reported.get("conditions", []) or []:
        if name := _clean(value):
            results.append({"name": name, "source": "reported", "mesh_id": None})
            reported_hints.extend(extract_reported_condition_hints(name))
    derived = trial.get("derivedSection", {}).get("conditionBrowseModule", {})
    for value in derived.get("meshes", []) or []:
        if isinstance(value, dict) and (name := _clean(value.get("term"))):
            results.append({"name": name, "source": "derived", "mesh_id": _clean(value.get("id"))})
    criteria = (
        trial.get("protocolSection", {}).get("eligibilityModule", {}).get("eligibilityCriteria")
    )
    results.extend(extract_eligibility_conditions(criteria))
    identification = trial.get("protocolSection", {}).get("identificationModule", {})
    for field in ("officialTitle", "briefTitle"):
        results.extend(extract_title_conditions(identification.get(field)))
    results.extend(reported_hints)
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
            results.append({"name": name, "source": "derived", "mesh_id": _clean(value.get("id"))})
    return _terms(results)
