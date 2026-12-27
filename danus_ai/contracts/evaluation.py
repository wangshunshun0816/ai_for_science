from decimal import Decimal
from typing import Self, TypeVar

from pydantic import ValidationError, field_validator, model_validator

from .base import AuthoritativeRecord, StrictContract
from .guards import ContractBlocked
from .references import DecimalText, RecordLocator, ScientificRef, Text


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("Blank text is forbidden")
    return value


def _exact(*refs: ScientificRef | RecordLocator) -> None:
    for ref in refs:
        for part in ref.model_dump().values():
            if isinstance(part, str):
                _nonblank(part)


def _unique(refs: list[ScientificRef] | list[RecordLocator]) -> None:
    if not refs:
        raise ValueError("References must be nonempty")
    for index, ref in enumerate(refs):
        if ref in refs[:index]:
            raise ValueError("Duplicate reference")


class ProductUseEvent(AuthoritativeRecord):
    locator: RecordLocator
    product_ref: ScientificRef
    adopted: bool
    human_ref: RecordLocator
    reason: Text
    follow_up: Text

    @field_validator("reason", "follow_up")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _nonblank(value)

    @model_validator(mode="after")
    def validate_refs(self) -> Self:
        _exact(self.locator, self.human_ref, self.product_ref)
        if self.locator.record_type != "ProductUseEvent":
            raise ValueError("Expected ProductUseEvent locator")
        if self.human_ref.record_type != "PersonalAccount":
            raise ValueError("Expected PersonalAccount human_ref")
        return self


class CampaignInputs(StrictContract):
    construction: DecimalText
    annotation_review: DecimalText
    roles_experiments: DecimalText
    failed_retries: DecimalText
    data_resources: DecimalText
    analysis: DecimalText
    publication: DecimalText
    funding_source: Text
    labor_source: Text

    @field_validator(
        "construction",
        "annotation_review",
        "roles_experiments",
        "failed_retries",
        "data_resources",
        "analysis",
        "publication",
    )
    @classmethod
    def validate_cost(cls, value: str) -> str:
        amount = Decimal(value)
        if not amount.is_finite() or amount < 0:
            raise ValueError("Expected a finite nonnegative amount")
        return value

    @field_validator("funding_source", "labor_source")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _nonblank(value)


class EvaluationCampaign(AuthoritativeRecord):
    locator: RecordLocator
    frozen_scope_ref: ScientificRef
    truth_refs: list[ScientificRef]
    producer_ref: RecordLocator
    evaluator_ref: RecordLocator
    inputs: CampaignInputs
    report_refs: list[RecordLocator]

    @model_validator(mode="after")
    def validate_refs(self) -> Self:
        _exact(
            self.locator,
            self.frozen_scope_ref,
            self.producer_ref,
            self.evaluator_ref,
            *self.truth_refs,
            *self.report_refs,
        )
        if self.locator.record_type != "EvaluationCampaign":
            raise ValueError("Expected EvaluationCampaign locator")
        if self.frozen_scope_ref.object_type != "Scope":
            raise ValueError("Expected Scope reference")
        for account in (self.producer_ref, self.evaluator_ref):
            if account.record_type != "PersonalAccount":
                raise ValueError("Expected PersonalAccount reference")
        if self.producer_ref.record_id == self.evaluator_ref.record_id:
            raise ValueError("Producer and evaluator must be distinct")
        _unique(self.truth_refs)
        _unique(self.report_refs)
        # Fail closed pending an approved R22 report vocabulary.
        if any(ref.record_type != "EvaluationReport" for ref in self.report_refs):
            raise ValueError("Expected EvaluationReport reference")
        return self


_Record = TypeVar("_Record", bound=AuthoritativeRecord)


def _check(
    record_type: type[_Record],
    value: _Record,
    trusted: _Record | None,
) -> _Record:
    if trusted is None:
        raise ContractBlocked("Missing trusted record")
    if type(value) is not record_type or type(trusted) is not record_type:
        raise ContractBlocked("Unexpected record type")
    try:
        candidate = record_type.model_validate(value)
        expected = record_type.model_validate(trusted)
    except ValidationError as exc:
        raise ContractBlocked("Invalid record") from exc
    if candidate != expected:
        raise ContractBlocked("Record differs from trusted record")
    return candidate


def check_product_use_event(
    value: ProductUseEvent,
    trusted: ProductUseEvent | None,
) -> None:
    _check(ProductUseEvent, value, trusted)


def require_adoption(
    value: ProductUseEvent,
    trusted: ProductUseEvent | None,
) -> None:
    if not _check(ProductUseEvent, value, trusted).adopted:
        raise ContractBlocked("Product was not adopted")


def check_evaluation_campaign(
    value: EvaluationCampaign,
    trusted: EvaluationCampaign | None,
) -> None:
    _check(EvaluationCampaign, value, trusted)
