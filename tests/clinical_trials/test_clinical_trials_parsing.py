from __future__ import annotations

import json
from pathlib import Path

from document_tools.clients.clinical_trials import (
    build_trial_document,
    parse_intervention_types,
    parse_trial_age,
    parse_trial_sex,
    simplify_trial_locations,
)

DATA = Path(__file__).parent.parent / "data" / "api"


def _trial() -> dict:
    return json.loads((DATA / "clinicaltrials_NCT05919264.json").read_text())


def test_parse_demographics_from_recorded_trial():
    trial = _trial()

    assert parse_trial_age(trial) == "ADULT"
    assert parse_trial_sex(trial) is None  # API value is ALL
    assert parse_intervention_types(trial) == "DRUG"


def test_build_trial_document_from_recorded_trial():

    content = build_trial_document(_trial())

    assert content is not None
    assert content.startswith("# A Phase 1/2 Study of FOG-001")
    assert "## Eligibility Criteria" in content
    assert "## Locations" in content
    assert "## Conditions" in content
    assert "## Interventions" in content
    assert "## Arms" in content
    assert "APC LoF mutations" in content


def test_simplify_locations_on_recorded_trial_document():
    content = build_trial_document(_trial())
    assert content is not None

    simplified = simplify_trial_locations(content, max_locations=5)

    assert len(simplified.splitlines()) < len(content.splitlines())
    assert "* United States" in simplified
    assert "* Australia" in simplified
