from __future__ import annotations

import json
from pathlib import Path

import pytest

import document_tools.clients.clinical_trials as ct

DATA = Path(__file__).parent.parent / "data" / "api"


def _trial(name: str = "clinicaltrials_NCT05919264.json") -> dict:
    return json.loads((DATA / name).read_text())


def test_build_trial_document_rejects_missing_title(caplog):
    trial = _trial()
    identification = trial["protocolSection"]["identificationModule"]
    identification.pop("officialTitle", None)
    identification.pop("briefTitle", None)
    assert ct.build_trial_document(trial) is None
    assert "no title" in caplog.text


def test_build_trial_document_rejects_missing_description_summary_and_eligibility(caplog):
    trial = _trial()
    protocol = trial["protocolSection"]
    protocol["descriptionModule"] = {}
    protocol["eligibilityModule"].pop("eligibilityCriteria", None)
    assert ct.build_trial_document(trial) is None
    assert "eligibility" in caplog.text.lower()


def test_build_trial_document_normalizes_only_top_level_section_whitespace():
    trial = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT00000001", "briefTitle": "Trial"},
            "descriptionModule": {"briefSummary": "Summary line 1.\n\n\nSummary line 2.\n"},
            "eligibilityModule": {"eligibilityCriteria": "\nInclusion\n\n\nExclusion\n"},
            "contactsLocationsModule": {
                "locations": [{"facility": "Hospital", "city": "Vancouver", "country": "Canada"}]
            },
            "conditionsModule": {"conditions": ["Cancer"]},
            "armsInterventionsModule": {
                "interventions": [{"name": "Drug A", "armGroupLabels": ["Arm A"]}],
                "armGroups": [
                    {
                        "label": "Arm A",
                        "description": "Arm paragraph 1.\n\n\nArm paragraph 2.",
                        "interventionNames": ["Drug A"],
                    }
                ],
            },
        }
    }

    text = ct.build_trial_document(trial)

    assert text is not None
    assert "Summary line 1.\n\n\nSummary line 2." in text
    assert "Inclusion\n\n\nExclusion" in text
    assert "Arm paragraph 1.\n\n\nArm paragraph 2." in text
    assert "Summary line 2.\n\n## Eligibility Criteria" in text
    assert "Exclusion\n\n## Locations" in text
    assert "* Hospital, Vancouver, Canada\n\n## Conditions" in text
    assert "* Cancer\n\n## Interventions" in text
    assert "* Drug A (arms: Arm A)\n\n## Arms" in text
    assert text.endswith("\n")


def test_build_trial_document_skips_unlabelled_interventions_and_arms():
    trial = _trial()
    arms = trial["protocolSection"]["armsInterventionsModule"]
    arms["interventions"] = [
        {},
        {"name": "Recorded-style drug", "type": "DRUG", "armGroupLabels": ["Dose escalation"]},
    ]
    arms["armGroups"] = [
        {},
        {
            "label": "Dose escalation",
            "description": "Dose escalation description",
            "interventionNames": ["Recorded-style drug"],
        },
    ]
    text = ct.build_trial_document(trial)
    assert text is not None
    assert "* Recorded-style drug (arms: Dose escalation)" in text
    assert "### Dose escalation" in text
    assert "Dose escalation description" in text
    assert "* Recorded-style drug" in text


def test_simplify_trial_locations_returns_unchanged_without_location_section():
    text = "# Trial\n\n## Eligibility Criteria\n\nAdults only"
    assert ct.simplify_trial_locations(text) == text


def test_simplify_trial_locations_returns_unchanged_when_under_limit():
    text = "# Trial\n\n## Locations\n\n* Vancouver, Canada\n* Seattle, United States\n\n## Conditions\n\n* Cancer\n"
    assert ct.simplify_trial_locations(text, max_locations=5) == text


def test_build_trial_document_from_recorded_trial():
    content = ct.build_trial_document(_trial())

    assert content is not None
    assert content.startswith("# A Phase 1/2 Study of FOG-001")
    assert "## Eligibility Criteria" in content
    assert "## Locations" in content
    assert "## Conditions" in content
    assert "## Interventions" in content
    assert "## Arms" in content
    assert "APC LoF mutations" in content


def test_simplify_locations_on_recorded_trial_document():
    content = ct.build_trial_document(_trial())
    assert content is not None

    simplified = ct.simplify_trial_locations(content, max_locations=5)

    assert len(simplified.splitlines()) < len(content.splitlines())
    assert "* United States" in simplified
    assert "* Australia" in simplified
