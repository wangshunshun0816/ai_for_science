from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError

from danus_ai.contracts.evaluation import ProductUseEvent, require_adoption
from danus_ai.contracts.first_objects import CandidateDraft
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.messages import AuthorizedDelegation
from danus_ai.contracts.projections import content_version

from .candidates import CandidateStore, CandidateView


@dataclass(frozen=True)
class ScopedAdoption:
    """From a trusted service port only. Not a user-supplied authorization."""

    tenant_id: str
    project_id: str
    event: ProductUseEvent


def resolve_adopted_candidate(
    store: CandidateStore,
    event: ProductUseEvent,
    trusted: ScopedAdoption | None,
    read: AuthorizedDelegation,
    now: datetime,
) -> CandidateView:
    """Resolve an adoption independently trusted and scoped by the caller."""
    if not isinstance(trusted, ScopedAdoption):
        raise ContractBlocked("ADOPTION_NOT_FOUND")
    require_adoption(event, trusted.event)
    if type(read) is not AuthorizedDelegation:
        raise ContractBlocked("Unexpected delegation type")

    try:
        event = ProductUseEvent.model_validate(event)
        ctx = read.request_context
        if (trusted.tenant_id, trusted.project_id) != (ctx.tenant_id, ctx.project_id):
            raise ContractBlocked("ADOPTION_SCOPE_MISMATCH")
        target = event.product_ref
        if target.object_type != "CandidateHypothesis" or target not in read.grant.target_refs:
            raise ContractBlocked("REFERENCE_UNAVAILABLE")

        view = store.query(target, read, now)
        if type(view) is not CandidateView:
            raise ContractBlocked("Unexpected candidate type")
        view = CandidateView.model_validate(view)
        if (view.object_id, view.content_version) != (
            target.object_id,
            target.content_version,
        ):
            raise ContractBlocked("VERSION_MISMATCH")

        draft = CandidateDraft.model_validate(
            view.model_dump(include=set(CandidateDraft.model_fields))
        )
        if (
            content_version(draft, read.request_context, store.authorities)
            != target.content_version
        ):
            raise ContractBlocked("VERSION_MISMATCH")
        return view
    except ValidationError as exc:
        raise ContractBlocked("Invalid adoption resolution record") from exc
