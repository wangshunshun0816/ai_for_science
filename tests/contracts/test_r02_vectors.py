"""Independent wire examples. No new scientific IDs, privileges or state machines."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from danus_ai.contracts import canonicalize, content_id, validate_object, validate_transition
from danus_ai.contracts.api import schema_capabilities
from danus_ai.contracts.evaluation import (
    EvaluationCampaign,
    ProductUseEvent,
    check_evaluation_campaign,
    require_adoption,
)
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.learning import OutcomeLearningRecord, require_learning_target
from tests.contracts.test_q04_q05 import CTX, Port

VECTORS = json.loads((Path(__file__).parents[1] / "fixtures" / "r02_records.json").read_bytes())


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_roundtrip(name: str) -> None:
    data: dict[str, Any] = VECTORS[name]
    wire = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")
    access = schema_capabilities()["objects"]
    assert isinstance(access, dict) and access[name] == "service_owned"
    with pytest.raises(ContractBlocked, match="SERVICE_OWNED"):
        validate_object(name, wire)
    record = validate_object(name, wire, trusted=True)
    assert canonicalize(record.model_dump()) == wire
    with pytest.raises(ValidationError):
        validate_object(name, data | {"future_key": True}, trusted=True)
    with pytest.raises(ContractBlocked, match="CONTENT_ID_UNSUPPORTED"):
        content_id(record, CTX, Port())
    with pytest.raises(ContractBlocked, match="TRANSITION_UNSUPPORTED"):
        validate_transition(name, wire, trusted=True)


def test_consumer_guards() -> None:
    event = ProductUseEvent.model_validate(VECTORS["ProductUseEvent"])
    require_adoption(event, event.model_copy(deep=True))
    with pytest.raises(ContractBlocked):
        require_adoption(event, None)
    campaign = EvaluationCampaign.model_validate(VECTORS["EvaluationCampaign"])
    check_evaluation_campaign(campaign, campaign.model_copy(deep=True))
    with pytest.raises(ContractBlocked):
        check_evaluation_campaign(campaign, campaign.model_copy(update={"truth_refs": []}))
    learning = OutcomeLearningRecord.model_validate(VECTORS["OutcomeLearningRecord"])
    require_learning_target(learning, learning.model_copy(deep=True), campaign.locator)
    with pytest.raises(ContractBlocked):
        require_learning_target(
            learning, learning, campaign.locator.model_copy(update={"revision": 2})
        )


@pytest.mark.parametrize("kind", ["EvaluationCampaign", "PersonalAccount", "Unknown"])
def test_report_must_be_report(kind: str) -> None:
    data = VECTORS["EvaluationCampaign"]
    with pytest.raises(ValidationError, match="EvaluationReport"):
        EvaluationCampaign.model_validate(
            data | {"report_refs": [data["locator"] | {"record_type": kind}]}
        )
