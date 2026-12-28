"""P5-4A: real internal invalidations only. M and L never issue events."""

from copy import deepcopy
from typing import Any

import pytest

from danus_ai.contracts import (
    check_reaudit_task,
    check_release_evidence,
    require_unaffected_confirmation,
)
from danus_ai.contracts.audit_evidence import ReleaseEvidenceBinding
from danus_ai.contracts.claims import ClaimScience, claim_content_version
from danus_ai.contracts.guards import ContractBlocked
from tests.contracts.test_audit_evidence import AuditSource
from tests.contracts.test_batch5 import NOW
from tests.contracts.test_invalidation import VECTORS, Source, execute, loc, sci
from tests.contracts.test_q04_q05 import manifest

BLOCK = "INVALIDATION_SOURCE_VERIFICATION_REQUIRED"


def make(mp: pytest.MonkeyPatch, source: str, target: str, extra: tuple[str, ...] = ()) -> Source:
    # J requires E and M. K requires J and L. U has no connection.
    template = Source()
    spec: dict[str, dict[str, Any]] = {}
    refs: dict[str, dict[str, Any]] = {}
    parents = {"E": (), "M": (), "L": (), "J": ("E", "M"), "K": ("J", "L"), "U": extra}
    for name, ids in parents.items():
        body = deepcopy(template.bodies[template.key(template.source_ref.locator)]["science"])
        body["statement"] = name
        snap = sci("SourceSnapshot", "snap-" + name)
        if name == "M":
            body.update(
                kind="theorem_ref",
                outcome=None,
                origin_binding=dict(
                    origin="math_reference", fact_id="danus_fact:demo", snapshot_ref=snap
                ),
            )
        elif name == "L":
            body.update(
                origin_binding=dict(
                    origin="external_report",
                    source=dict(snapshot_ref=snap, location=dict(kind="page", locator="8")),
                )
            )
        else:
            body["origin_binding"]["premise_refs"] = [
                sci("ClaimNode", k, refs[k]["content_version"]) for k in ids
            ]
        spec[name] = body
        version = claim_content_version(
            ClaimScience.model_validate(body), template.authorized.request_context, template
        )
        refs[name] = dict(locator=loc("ClaimNode", name).model_dump(), content_version=version)
    with mp.context() as temp:
        temp.setitem(
            VECTORS,
            "claims",
            {
                k: dict(ref=v)
                for k, v in (
                    refs
                    | dict(
                        source=refs[source],
                        dependent=refs[target],
                        via=refs["M"],
                        comparison=refs["L"],
                    )
                ).items()
            },
        )
        f = Source()
    for name, body in spec.items():
        ref = f.refs[name]
        f.put(ref.locator, dict(**ref.model_dump(), **f.owned(), science=body))
    edges = []
    pending = [target]
    while pending:
        child = pending.pop()
        for parent in parents[child]:
            edges.append(f.edge(child, parent, "requires"))
            pending.append(parent)
    f.put(f.graph, f.bodies[f.key(f.graph)] | dict(edges=edges))
    return f


@pytest.mark.parametrize(("src", "dst"), [("E", "J"), ("E", "K"), ("J", "K")])
def test_five_node_alarm(monkeypatch: pytest.MonkeyPatch, src: str, dst: str) -> None:
    f = make(monkeypatch, src, dst)
    assert execute(f)["status"] == "needs_reaudit"
    assert check_reaudit_task(f.task, f.query(), f.authorized, NOW, f).affected_refs == [
        f.target_ref
    ]
    with pytest.raises(ContractBlocked, match="CONFIRMATION_DEPENDENCY_NEEDS_REAUDIT"):
        require_unaffected_confirmation(f.query(), f.authorized, NOW, f, read_purpose="read")


@pytest.mark.parametrize("parents", [("M",), ("L",), ("M", "L")])
def test_not_cleared(monkeypatch: pytest.MonkeyPatch, parents: tuple[str, ...]) -> None:
    f = make(monkeypatch, "E", "U", parents)
    g = f.bodies[f.key(f.graph)]
    f.put(f.graph, g | dict(edges=[*g["edges"], f.edge("U", "E", "contradicts")]))
    with pytest.raises(ContractBlocked, match=BLOCK):
        execute(f)
    with pytest.raises(ContractBlocked, match=BLOCK):
        require_unaffected_confirmation(f.query(), f.authorized, NOW, f, read_purpose="read")
    with pytest.raises(ContractBlocked, match=BLOCK):
        check_reaudit_task(f.task, f.query(), f.authorized, NOW, f)


@pytest.mark.parametrize("leaf", ["M", "L"])
def test_leaf_cannot_hide_an_upstream(monkeypatch: pytest.MonkeyPatch, leaf: str) -> None:
    f = make(monkeypatch, "E", "K")
    g = f.bodies[f.key(f.graph)]
    f.put(f.graph, g | dict(edges=[*g["edges"], f.edge(leaf, "E", "requires")]))
    with pytest.raises(ContractBlocked, match="INVALIDATION_GRAPH_PREMISES_MISMATCH"):
        execute(f)


@pytest.mark.parametrize(("src", "dst"), [("E", "M"), ("E", "L"), ("J", "M"), ("J", "L")])
def test_no_spurious_alarm_or_clearance(
    monkeypatch: pytest.MonkeyPatch, src: str, dst: str
) -> None:
    f = make(monkeypatch, src, dst)
    with pytest.raises(ContractBlocked, match=BLOCK):
        execute(f)
    assert f.task not in f.body_reads


def test_internal_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    f = make(monkeypatch, "J", "E")
    assert execute(f)["status"] == "no_dependency_on_source"
    require_unaffected_confirmation(f.query(), f.authorized, NOW, f, read_purpose="read")


@pytest.mark.parametrize("dst", ["U", "K"])
def test_release_inventory_cannot_supply_confirmation(
    monkeypatch: pytest.MonkeyPatch, dst: str
) -> None:
    a = AuditSource()
    m = manifest()
    a.put(m.release_ref, m.model_dump())
    for ref in (m.evidence_snapshot_ref, *m.check_report_refs):
        a.put(
            ref, {"locator": ref.model_dump(), "scope": m.scope.model_dump(), "result": "checked"}
        )
    a.release_binding = ReleaseEvidenceBinding(
        m.release_ref, a.owner, m.evidence_snapshot_ref, m.scope, tuple(m.check_report_refs)
    )
    # Inventory/get is neither an effective_status grant nor an impact decision.
    check_release_evidence(m, a.auth, NOW, a)
    from danus_ai.contracts.api import schema_capabilities

    caps = schema_capabilities()["audit_evidence"]
    assert isinstance(caps, dict) and caps["result_qualification"] == "evidence_checked_only"
    assert "release_authorization" in caps["unsupported"]
    f = make(monkeypatch, "E", dst, ("L",))
    with pytest.raises(ContractBlocked, match="DELEGATION"):
        require_unaffected_confirmation(f.query(), a.auth, NOW, a, read_purpose="read")
    with pytest.raises(ContractBlocked, match="DELEGATION"):
        check_release_evidence(m, f.authorized, NOW, a)
    with pytest.raises(
        ContractBlocked, match=BLOCK if dst == "U" else "CONFIRMATION_DEPENDENCY_NEEDS_REAUDIT"
    ):
        require_unaffected_confirmation(f.query(), f.authorized, NOW, f, read_purpose="read")


@pytest.mark.parametrize("leaf", ["L", "M"])
def test_no_short_circuit(monkeypatch: pytest.MonkeyPatch, leaf: str) -> None:
    f = make(monkeypatch, "E", "K")
    ref = f.refs[leaf].locator
    f.denied.add(f.key(ref))
    with pytest.raises(ContractBlocked, match="INVALIDATION_REFERENCE_UNAVAILABLE"):
        execute(f)
    assert ref not in f.body_reads


@pytest.mark.parametrize("missing", ["M", "L"])
def test_missing_edge(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    f = make(monkeypatch, "E", "K")
    g = f.bodies[f.key(f.graph)]
    f.put(
        f.graph,
        g
        | dict(
            edges=[e for e in g["edges"] if e["premise_ref"]["locator"]["record_id"] != missing]
        ),
    )
    with pytest.raises(ContractBlocked, match="INVALIDATION_GRAPH_PREMISES_MISMATCH"):
        execute(f)
