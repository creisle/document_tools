"""Version-independent extraction rules for trial condition/drug term storage."""

import copy
import json
from pathlib import Path

import pytest

from document_tools.parsers.trial_terms import (
    extract_reported_condition_hints,
    extract_trial_conditions,
    extract_trial_drugs,
)

DATA = Path(__file__).parent.parent / "data" / "api"


def test_conditions_only_explicit_and_direct_mesh_matches():
    trial = {
        "protocolSection": {"conditionsModule": {"conditions": ["  Melanoma ", "Melanoma", ""]}},
        "derivedSection": {
            "conditionBrowseModule": {
                "meshes": [{"id": "D008545", "term": "Melanoma"}, {"id": "D0001", "term": "Tumor"}],
                "ancestors": [{"id": "D009369", "term": "Neoplasms"}],
                "browseLeaves": [{"name": "Unwanted leaf"}],
            }
        },
    }
    assert extract_trial_conditions(trial) == [
        {"name": "Melanoma", "source": "reported", "mesh_id": None},
        {"name": "Melanoma", "source": "derived", "mesh_id": "D008545"},
        {"name": "Tumor", "source": "derived", "mesh_id": "D0001"},
    ]


def test_drugs_only_drug_interventions_and_direct_meshes():
    trial = {
        "protocolSection": {
            "armsInterventionsModule": {
                "interventions": [
                    {"type": "DRUG", "name": "Aspirin"},
                    {"type": "DRUG", "name": "Aspirin"},
                    {"type": "BIOLOGICAL", "name": "Cell infusion"},
                    {"type": "DEVICE", "name": "Pump"},
                    {"type": "DRUG", "name": " "},
                ]
            }
        },
        "derivedSection": {
            "interventionBrowseModule": {
                "meshes": [{"id": "D001241", "term": "Aspirin"}],
                "ancestors": [{"term": "Analgesics"}],
            }
        },
    }
    assert extract_trial_drugs(trial) == [
        {"name": "Aspirin", "source": "reported", "mesh_id": None},
        {"name": "Aspirin", "source": "derived", "mesh_id": "D001241"},
    ]


def test_real_api_trial_derived_mesh_does_not_include_ancestors():
    trial = json.loads((DATA / "clinicaltrials_NCT05267626.json").read_text())
    conditions = extract_trial_conditions(trial)
    drugs = extract_trial_drugs(trial)
    condition_names = {(item["source"], item["name"]) for item in conditions}
    drug_names = {(item["source"], item["name"]) for item in drugs}
    assert ("reported", "Advanced Solid Tumor") in condition_names
    assert ("derived", "Melanoma") in condition_names
    assert ("derived", "avelumab") in drug_names
    assert ("derived", "Nivolumab") in drug_names
    assert ("derived", "Neoplasms") not in condition_names
    assert ("derived", "Antibodies, Monoclonal") not in drug_names


def test_extraction_does_not_modify_original_trial():
    trial = json.loads((DATA / "clinicaltrials_NCT05267626.json").read_text())
    original = copy.deepcopy(trial)
    extract_trial_conditions(trial)
    extract_trial_drugs(trial)
    assert trial == original


def test_missing_modules_return_empty_lists():
    assert extract_trial_conditions({}) == []
    assert extract_trial_drugs({}) == []


def test_mutation_qualified_solid_tumor_is_extracted_from_reported_conditions():
    # NCT03600883 historical condition (no solid-tumour phrase in eligibility).
    condition = "KRAS p.G12C Mutant Advanced Solid Tumors"
    trial = {
        "protocolSection": {
            "conditionsModule": {"conditions": [condition]},
            "eligibilityModule": {
                "eligibilityCriteria": (
                    "Inclusion Criteria:\nLocally advanced or metastatic malignancy with KRAS p.G12C."
                )
            },
        }
    }
    assert extract_trial_conditions(trial) == [
        {"name": condition, "source": "reported", "mesh_id": None},
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None},
    ]


@pytest.mark.parametrize(
    "condition",
    [
        "KRAS p.G12C Mutant Advanced Solid Tumors",
        "Advanced Solid Tumors With KRAS p.G12C Mutation",
        "ERBB2-amplified malignant solid neoplasms",
        "ALK-positive solid malignancies",
        "Metastatic solid cancers with BRAF V600E",
        "Unresectable solid tumours",
    ],
)
def test_condition_label_with_explicit_solid_neoplasm(condition):
    assert extract_reported_condition_hints(condition) == [
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None}
    ]


@pytest.mark.parametrize(
    "condition",
    [
        "Locally advanced or metastatic malignancy with KRAS p.G12C mutation",
        "KRAS G12C mutation",
        "Non-solid tumors",
    ],
)
def test_condition_label_does_not_infer_generic_cancer_from_mutation_only(condition):
    assert extract_reported_condition_hints(condition) == []


@pytest.mark.parametrize(
    "reported,expected",
    [
        ("BRAF V600E-mutated melanoma", "melanoma"),
        ("BRAF-mutated melanoma", "melanoma"),
        ("HER2-positive breast cancer", "breast cancer"),
        ("HER2+ Breast Cancer", "Breast Cancer"),
        ("EGFR exon 19 deletion-positive NSCLC", "NSCLC"),
        ("NTRK1 fusion-positive sarcoma", "sarcoma"),
        ("ALK-positive lung adenocarcinoma", "lung adenocarcinoma"),
        ("BRCA1-mutated ovarian clear cell carcinoma", "ovarian clear cell carcinoma"),
        ("BRAF V600E melanoma", "melanoma"),
    ],
)
def test_molecular_qualifiers_stripped_across_disease_types(reported, expected):
    assert extract_reported_condition_hints(reported) == [
        {"name": expected, "source": "extracted", "mesh_id": None}
    ]


@pytest.mark.parametrize(
    "reported",
    [
        "Locally advanced or metastatic malignancy with KRAS p.G12C mutation",
        "KRAS G12C mutation",
        "KRAS-mutant malignancy",
        "BRAF-mutated cancer",
        "HER2-positive malignancy",
        "HER2-positive",
        "Non-solid tumors",
    ],
)
def test_biomarker_removal_does_not_infer_unspecified_cancer(reported):
    assert extract_reported_condition_hints(reported) == []


def test_title_extracted_when_conditions_and_eligibility_omit_solid_tumour():
    trial = {
        "protocolSection": {
            "identificationModule": {
                "officialTitle": "Study in Selected Advanced Unresectable and Metastatic Solid Tumors",
                "briefTitle": "Biomarker-guided study",
            },
            "conditionsModule": {"conditions": ["Melanoma", "Lung Neoplasms"]},
            "eligibilityModule": {
                "eligibilityCriteria": "Inclusion Criteria:\nSpecific cohorts only"
            },
        }
    }
    assert extract_trial_conditions(trial) == [
        {"name": "Melanoma", "source": "reported", "mesh_id": None},
        {"name": "Lung Neoplasms", "source": "reported", "mesh_id": None},
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None},
    ]


def test_title_and_eligibility_solid_tumour_deduplicated():
    trial = {
        "protocolSection": {
            "identificationModule": {"briefTitle": "Phase I Study in Solid Tumors"},
            "eligibilityModule": {"eligibilityCriteria": "Inclusion Criteria:\nSolid tumour"},
        }
    }
    assert extract_trial_conditions(trial) == [
        {"name": "Solid Tumor", "source": "extracted", "mesh_id": None}
    ]
