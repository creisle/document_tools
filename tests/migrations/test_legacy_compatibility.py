import json
from pathlib import Path

import document_tools.clients.clinical_trials as ct

DATA = Path(__file__).parent.parent / "data" / "api"


def _trial() -> dict:
    return json.loads((DATA / "clinicaltrials_NCT05919264.json").read_text())


def test_get_trial_version_supports_legacy_last_update_post_date():
    trial = _trial()
    status = trial["protocolSection"]["statusModule"]
    status.pop("lastUpdatePostDateStruct", None)
    status["lastUpdatePostDate"] = "2026-08-17"
    assert ct._get_trial_version(trial) == "2026-08-17"
