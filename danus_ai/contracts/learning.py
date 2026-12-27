from typing import Literal, Self, Sequence

from pydantic import ValidationError, model_validator

from .base import AuthoritativeRecord
from .guards import ContractBlocked
from .references import RecordLocator, ScientificRef, Text


def _check_ref(ref: RecordLocator | ScientificRef) -> None:
    for field in ref.model_dump(mode="python").values():
        if isinstance(field, str) and not field.strip():
            raise ValueError("Blank reference field")


def _check_refs(refs: Sequence[ScientificRef | RecordLocator]) -> None:
    for index, ref in enumerate(refs):
        _check_ref(ref)
        if ref in refs[:index]:
            raise ValueError("Duplicate reference")


class OutcomeLearningRecord(AuthoritativeRecord):
    locator: RecordLocator
    facts: list[Text]
    suspected_causes: list[Text]
    exclusions: list[Text]
    evidence_refs: list[ScientificRef]
    scope_ref: ScientificRef
    verification_status: Literal["unverified", "verified", "rejected"]
    allowed_reuse_refs: list[RecordLocator]

    @model_validator(mode="after")
    def _validate_record(self) -> Self:
        _check_ref(self.locator)
        if self.locator.record_type != "OutcomeLearningRecord":
            raise ValueError("Invalid record type")
        if not self.facts or not self.evidence_refs:
            raise ValueError("Facts and evidence are required")
        for items in (self.facts, self.suspected_causes, self.exclusions):
            if any(not item.strip() for item in items):
                raise ValueError("Blank text")
        _check_ref(self.scope_ref)
        if self.scope_ref.object_type != "Scope":
            raise ValueError("Invalid scope reference")
        _check_refs(self.evidence_refs)
        _check_refs(self.allowed_reuse_refs)
        if self.allowed_reuse_refs and self.verification_status != "verified":
            raise ValueError("Only verified learning may specify reuse targets")
        return self


def _checked_record(
    value: OutcomeLearningRecord,
    trusted: OutcomeLearningRecord | None,
) -> OutcomeLearningRecord:
    if trusted is None:
        raise ContractBlocked("Missing trusted learning record")
    try:
        candidate = OutcomeLearningRecord.model_validate(value)
        authoritative = OutcomeLearningRecord.model_validate(trusted)
    except ValidationError as exc:
        raise ContractBlocked("Invalid learning record") from exc
    if candidate != authoritative:
        raise ContractBlocked("Learning record mismatch")
    return authoritative


def check_outcome_learning_record(
    value: OutcomeLearningRecord,
    trusted: OutcomeLearningRecord | None,
) -> None:
    _checked_record(value, trusted)


def require_learning_target(
    value: OutcomeLearningRecord,
    trusted: OutcomeLearningRecord | None,
    target: RecordLocator,
) -> None:
    record = _checked_record(value, trusted)
    try:
        checked_target = RecordLocator.model_validate(target)
        _check_ref(checked_target)
    except ValueError as exc:
        raise ContractBlocked("Invalid learning target") from exc
    if record.verification_status != "verified" or checked_target not in record.allowed_reuse_refs:
        raise ContractBlocked("Learning reuse denied")
