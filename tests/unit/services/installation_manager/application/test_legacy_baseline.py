from __future__ import annotations

import json

from services.installation_manager.application.legacy_baseline import (
    BASELINE,
    PACKAGE,
    load_baseline,
)
from services.installation_manager.infrastructure.release_verification import TrustPolicy


def test_published_baseline_still_verifies_against_the_bridge_trust():
    trust = TrustPolicy.from_document(json.loads((PACKAGE / "catalog.json").read_bytes())["trust"])

    pin, release, compose = load_baseline(trust)

    assert pin == BASELINE
    assert (release.version, release.release_id) == ("1.24.0", BASELINE.release_id)
    assert compose == (PACKAGE / "compose.yaml").read_bytes()
