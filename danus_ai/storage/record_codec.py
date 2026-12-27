from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import TypeAlias

from pydantic import BaseModel

from danus_ai.contracts.canonicalization import canonicalize
from danus_ai.contracts.evaluation import EvaluationCampaign, ProductUseEvent
from danus_ai.contracts.learning import OutcomeLearningRecord
from danus_ai.contracts.references import RecordLocator
from danus_ai.contracts.signing import ReleaseManifestBody

BusinessRecord: TypeAlias = (
    OutcomeLearningRecord | EvaluationCampaign | ProductUseEvent | ReleaseManifestBody
)

_MODELS: dict[str, type[BusinessRecord]] = {
    "OutcomeLearningRecord": OutcomeLearningRecord,
    "EvaluationCampaign": EvaluationCampaign,
    "ProductUseEvent": ProductUseEvent,
    "ReleaseManifest": ReleaseManifestBody,
}


def _check(value: object, *, ref: bool = False) -> None:
    if isinstance(value, str):
        if "\x00" in value or (ref and not value.strip()):
            raise ValueError("Invalid string")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip() or "\x00" in key:
                raise ValueError("Invalid key")
            if not unicodedata.is_normalized("NFC", key):
                raise ValueError("Non-normalized key")
            _check(item, ref=ref)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check(item, ref=ref)


def _validated(model: BaseModel) -> bytes:
    if set(vars(model)) != set(type(model).model_fields):
        raise ValueError("Invalid model fields")
    data = model.model_dump(mode="json", warnings="error")
    _check(data, ref=type(model) is RecordLocator)
    body = canonicalize(data)
    if json.loads(body) != data or type(model).model_validate(model, strict=True) != model:
        raise ValueError("Lossy or invalid record")
    if type(model).model_validate_json(body, strict=True) != model:
        raise ValueError("Invalid round trip")
    return body


def locator(record: BusinessRecord) -> RecordLocator:
    try:
        ref = record.release_ref if isinstance(record, ReleaseManifestBody) else record.locator
        if type(ref) is not RecordLocator or _MODELS.get(ref.record_type) is not type(record):
            raise ValueError("Unsupported record")
        _validated(ref)
        return ref
    except Exception as exc:
        raise ValueError("Invalid locator") from exc


def encode(record: BusinessRecord) -> bytes:
    try:
        locator(record)
        return _validated(record)
    except Exception as exc:
        raise ValueError("Invalid record") from exc


def decode(ref: RecordLocator, body: bytes) -> BusinessRecord:
    try:
        if type(ref) is not RecordLocator or type(body) is not bytes:
            raise ValueError("Invalid input")
        _validated(ref)
        record = _MODELS[ref.record_type].model_validate_json(body, strict=True)
        if encode(record) != body or locator(record) != ref:
            raise ValueError("Record mismatch")
        return record
    except Exception as exc:
        raise ValueError("Invalid encoded record") from exc


def digest_of(record: BusinessRecord) -> str:
    return hashlib.sha256(encode(record)).hexdigest()
