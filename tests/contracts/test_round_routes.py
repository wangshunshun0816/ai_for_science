"""Synthetic seven-role handoff routes. Fixture routes grant no authorization."""

import json
from typing import Any

import pytest

from danus_ai.contracts.context import validate_context
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.planning import TaskKindFact
from danus_ai.contracts.role_outputs import (
    Handoff,
    HandoffDraft,
    HandoffMaterial,
    RoleOutputEnvelope,
    _output_refs,
    accept_handoff,
    validate_role_output,
)
from tests.contracts import test_batch7 as batch7
from tests.contracts.test_batch7 import NOW, Chain, identity, loc

ROLES = ("A1", "A2", "A3", "A4", "A5", "A7", "A12")
ROUTES = tuple(zip(ROLES, ROLES[1:] + ROLES[:1], strict=True))


@pytest.fixture(scope="module")
def role_bodies() -> dict[str, dict[str, Any]]:
    """Reuse the validated role payloads from the existing shape tests."""
    bodies = {v["role"]: v for v in batch7.seven_role_cases()}
    assert set(bodies) == set(ROLES)
    return bodies


@pytest.mark.parametrize(("sender", "receiver"), ROUTES)
def test_round_route(
    sender: str,
    receiver: str,
    role_bodies: dict[str, dict[str, Any]],
) -> None:
    c = Chain()
    r = c.reader
    facts = r.current_handoff
    assert facts is not None

    sender_contract = loc("RoleOutputContract", sender, 1)
    receiver_contract = loc("RoleOutputContract", receiver, 1)
    ctx = identity(receiver, "target", "design")
    kind = r.kind["design"]
    r.kind["design"] = TaskKindFact.model_validate(
        kind.model_dump()
        | {
            "contract": kind.contract.model_dump()
            | {
                "role": receiver,
                "output_contract_ref": receiver_contract.model_dump(),
            }
        }
    )
    r.targets.extend([sender_contract, receiver_contract])

    output = RoleOutputEnvelope.model_validate(
        {"contract_ref": sender_contract, "output": role_bodies[sender]}
    )
    draft = HandoffDraft.model_validate(
        c.handoff.draft.model_dump()
        | {
            "output": output.model_dump(),
            "receiver_role": receiver,
            "receiver_contract_ref": receiver_contract.model_dump(),
        }
    )
    handoff = Handoff.model_validate(c.handoff.model_dump() | {"draft": draft.model_dump()})

    transferred = [c.source, *_output_refs(output.output)]
    r.targets.extend(transferred)
    unique = {json.dumps(ref.model_dump(), sort_keys=True): ref for ref in transferred}
    current = facts.model_copy(
        update={
            "current": handoff,
            "reviewed_receiver_view": draft,
            "sender": facts.sender.model_copy(
                update={"role": sender, "output_contract_ref": sender_contract}
            ),
            "receiver": facts.receiver.model_copy(
                update={"role": receiver, "output_contract_ref": receiver_contract}
            ),
            "materials": [
                HandoffMaterial(
                    ref=ref,
                    source_refs=[],
                    visibility="receiver_visible",
                    kind="ordinary",
                    family_id=None,
                )
                for ref in unique.values()
            ],
        }
    )
    sending = identity(sender, "sender", "explore")
    previous = r.kind["explore"]
    r.kind["explore"] = TaskKindFact.model_validate(
        previous.model_dump()
        | {
            "contract": previous.contract.model_dump()
            | {"role": sender, "output_contract_ref": sender_contract.model_dump()}
        }
    )
    validate_role_output(output, sending, r, now=NOW)
    r.kind["explore"] = previous
    with pytest.raises(ContractBlocked):
        validate_role_output(output, sending, r, now=NOW)
    r.current_handoff = current
    accept_handoff(handoff, ctx, r, now=NOW)

    changed_draft = draft.model_copy(update={"stop_reason": f"{draft.stop_reason}-modified"})
    changed = handoff.model_copy(update={"draft": changed_draft})
    with pytest.raises(ContractBlocked):
        accept_handoff(changed, ctx, r, now=NOW)

    for field, endpoint, role in (
        ("sender", current.sender, sender),
        ("receiver", current.receiver, receiver),
    ):
        stale_endpoint = endpoint.model_copy(
            update={"output_contract_ref": loc("RoleOutputContract", role, 2)}
        )
        r.current_handoff = current.model_copy(update={field: stale_endpoint})
        with pytest.raises(ContractBlocked, match="HANDOFF_VERSION_STALE"):
            accept_handoff(handoff, ctx, r, now=NOW)


def test_exact_input() -> None:
    c = Chain()
    validate_context(c.context, c.a4, c.reader, now=NOW)
    first, *rest = c.context.inputs
    changed = first.model_copy(update={"ref": c.context.locator})
    with pytest.raises(ContractBlocked):
        validate_context(
            c.context.model_copy(update={"inputs": [changed, *rest]}), c.a4, c.reader, now=NOW
        )
