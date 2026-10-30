"""Rule-based extraction of broad tumour eligibility."""

import copy

import pytest

from document_tools.clients import clinical_trials as ct
from document_tools.parsers.trial_terms import (
    extract_eligibility_conditions,
    extract_eligibility_from_markdown,
    extract_trial_conditions,
)


@pytest.mark.parametrize(
    "phrase",
    [
        "solid tumor",
        "solid tumors",
        "solid tumour",
        "solid tumours",
        "advanced solid-tumour",
        "incurable SOLID TUMORS",
        "solid cancer",
        "solid cancers",
        "metastatic solid cancer",
    ],
)
def test_solid_tumour_spelling_and_number(phrase):
    assert extract_eligibility_conditions("Inclusion Criteria:\nPatients with " + phrase) == [
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None}
    ]


def test_real_advanced_metastatic_solid_cancer_eligibility():
    criteria = (
        "Histologically confirmed ER+ and/or PR+ advanced or metastatic solid cancer "
        "including ovarian cancer (cohort 1), endometrial cancer (cohort 2), or breast cancer "
        "(cohort 3) (Figure 1). ER and/or PR positivity is defined as >10% "
        "immunohistochemical staining of any intensity. Cohort 3 will be enriched to "
        "include at least 7 patients naive to any PI3Ki in Stage 1 and also in Stage 2."
    )
    assert extract_eligibility_conditions(criteria) == [
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None}
    ]


def test_solid_cancer_in_exclusion_section_is_ignored():
    criteria = "Inclusion Criteria:\nAdults with melanoma.\nExclusion Criteria:\nSolid cancer."
    assert extract_eligibility_conditions(criteria) == []


def test_exclusion_mentions_alone_do_not_match():
    criteria = """Inclusion Criteria:
Adults with melanoma.
Exclusion Criteria:
Patients with solid tumours are excluded.
"""
    assert extract_eligibility_conditions(criteria) == []


def test_inclusion_matches_despite_exclusion():
    criteria = """**Inclusion Criteria:**
Adults with an incurable solid tumour.
**Exclusion Criteria:**
Any other solid tumour.
"""
    assert len(extract_eligibility_conditions(criteria)) == 1


def test_exclusion_only_does_not_generate_false_positive():
    assert extract_eligibility_conditions("Exclusion Criteria:\nSolid tumours excluded.") == []


def test_unstructured_criteria_assumed_inclusion_for_recall():
    assert len(extract_eligibility_conditions("Solid tumors should be excluded.")) == 1


def test_inline_inclusion_heading_and_multiple_sections():
    criteria = """Inclusion Criteria: melanoma cases
Exclusion Criteria: no solid tumors
Key Inclusion Criteria: histologically proven solid malignancies
Inclusion Criteria: histologically proven solid tumours
"""
    assert len(extract_eligibility_conditions(criteria)) == 1


@pytest.mark.parametrize(
    "phrase",
    [
        "Malignancy of other histology with DDR2 mutation",
        "malignancies of other histologies with a BRAF mutation",
        "cancer of any histology with a targetable variant",
    ],
)
def test_other_histology_extracted_as_generic_malignancy(phrase):
    assert extract_eligibility_conditions("iii) " + phrase) == [
        {"name": "Malignant Neoplasm", "source": "extracted", "mesh_id": None}
    ]


def test_other_histology_rule_does_not_require_solid_tumour_or_ignore_exclusion():
    criteria = """Inclusion Criteria:
Patients with melanoma.
Exclusion Criteria:
Malignancy of other histology with DDR2 mutation.
"""
    assert extract_eligibility_conditions(criteria) == []


def test_other_histology_and_solid_tumour_both_extracted():
    conditions = extract_eligibility_conditions(
        "Inclusion Criteria:\nSolid tumours or malignancy of other histology"
    )
    assert [condition["name"] for condition in conditions] == ["Solid Tumor", "Malignant Neoplasm"]


def test_other_malignancy_in_exclusion_or_history_does_not_match():
    assert (
        extract_eligibility_conditions(
            "Inclusion Criteria:\nNo prior history of other malignancies."
        )
        == []
    )


def test_no_eligibility_does_not_extract():
    trial = {
        "protocolSection": {
            "conditionsModule": {"conditions": ["Melanoma"]},
            "descriptionModule": {"briefSummary": "Solid tumors"},
        }
    }
    assert extract_trial_conditions(trial) == [
        {"name": "Melanoma", "source": "reported", "mesh_id": None}
    ]


def test_trial_extraction_preserves_reported_derived_and_original():
    trial = {
        "protocolSection": {
            "conditionsModule": {"conditions": ["Melanoma", "Solid Tumor"]},
            "eligibilityModule": {"eligibilityCriteria": "Adults with incurable solid tumours"},
        },
        "derivedSection": {
            "conditionBrowseModule": {"meshes": [{"id": "D009369", "term": "Neoplasms"}]}
        },
    }
    original = copy.deepcopy(trial)
    assert extract_trial_conditions(trial) == [
        {"name": "Melanoma", "source": "reported", "mesh_id": None},
        {"name": "Solid Tumor", "source": "reported", "mesh_id": None},
        {"name": "Neoplasms", "source": "derived", "mesh_id": "D009369"},
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None},
    ]
    assert trial == original


def test_extract_only_eligibility_section_from_generated_document():
    trial = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT04273061", "briefTitle": "Sample trial"},
            "descriptionModule": {"briefSummary": "Solid tumors are studied"},
            "eligibilityModule": {
                "eligibilityCriteria": "Inclusion Criteria:\nincurable solid tumour"
            },
            "conditionsModule": {"conditions": ["Melanoma"]},
        }
    }
    document = ct.build_trial_document(trial)
    assert document is not None
    criteria = extract_eligibility_from_markdown(document)
    assert criteria is not None and "incurable solid tumour" in criteria
    assert "## Conditions" not in criteria and "Solid tumors are studied" not in criteria


def test_missing_eligibility_section_not_treated_as_document_wide_inclusion():
    assert extract_eligibility_from_markdown("# Study about solid tumors") is None
