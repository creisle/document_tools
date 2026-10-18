"""Version-independent extraction rules for trial condition/drug term storage."""

import copy
import json
from pathlib import Path

from document_tools.parsers.trial_terms import extract_trial_conditions, extract_trial_drugs


DATA = Path(__file__).parent / "data" / "api"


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
