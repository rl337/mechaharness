"""Effect-time resource revalidation (MH-REALM-01)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from mechaharness.resource_effect_revalidation import revalidate_resource_effect

LEDGER = [
    {"resource_id": "repo:acme/widget", "operation": "edit"},
    {"resource_id": "object:X", "operation": "read"},
]


@dataclass(frozen=True)
class EffectCase:
    label: str
    effect: dict
    epoch: str | None
    child_widen: bool
    decision: str
    reason: str


@pytest.mark.parametrize(
    "case",
    [
        EffectCase(
            label="authorized_edit",
            effect={"resource_id": "repo:acme/widget", "operation": "edit"},
            epoch=None,
            child_widen=False,
            decision="allow",
            reason="ledger_match",
        ),
        EffectCase(
            label="wrong_repo",
            effect={"resource_id": "repo:evil/other", "operation": "edit"},
            epoch=None,
            child_widen=False,
            decision="deny",
            reason="unknown_resource",
        ),
        EffectCase(
            label="wrong_operation",
            effect={"resource_id": "object:X", "operation": "write"},
            epoch=None,
            child_widen=False,
            decision="deny",
            reason="resource_scope_miss",
        ),
        EffectCase(
            label="stale_epoch",
            effect={"resource_id": "repo:acme/widget", "operation": "edit"},
            epoch="e0",
            child_widen=False,
            decision="deny",
            reason="epoch_mismatch",
        ),
        EffectCase(
            label="child_widen",
            effect={"resource_id": "repo:acme/widget", "operation": "edit"},
            epoch=None,
            child_widen=True,
            decision="deny",
            reason="child_widen_refused",
        ),
    ],
    ids=lambda c: c.label,
)
def test_resource_effect_revalidation_matrix(case: EffectCase) -> None:
    report = revalidate_resource_effect(
        ledger=LEDGER,
        effect=case.effect,
        authorization_epoch="e1",
        effect_epoch=case.epoch,
        child_widens_resources=case.child_widen,
    )
    assert report["decision"] == case.decision
    assert report["reason"] == case.reason
    assert report["gate_status"] == "evaluated"
