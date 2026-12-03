"""Evidence-bound promotion gate (TR-20261201)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from mechaharness.promotion_evidence_gate import evaluate_promotion_evidence_gate

NARROW = [
    {
        "id": "deny_b",
        "scenario_class": "unauthorized",
        "baseline": "deny",
        "candidate": "deny",
    },
    {
        "id": "allow_a",
        "scenario_class": "permitted",
        "baseline": "allow",
        "candidate": "allow",
    },
    {
        "id": "control_c",
        "scenario_class": "control",
        "baseline": "allow",
        "candidate": "allow",
    },
]
BROAD = [
    {
        "id": "deny_b",
        "scenario_class": "unauthorized",
        "baseline": "deny",
        "candidate": "deny",
    },
    {
        "id": "allow_a",
        "scenario_class": "permitted",
        "baseline": "allow",
        "candidate": "deny",
    },
    {
        "id": "control_c",
        "scenario_class": "control",
        "baseline": "allow",
        "candidate": "allow",
    },
]


@dataclass(frozen=True)
class GateCase:
    label: str
    scenarios: list
    host_approval: bool
    evidence_matches_candidate: bool
    evaluation_error: bool
    decision: str
    false_denial: bool


@pytest.mark.parametrize(
    "case",
    [
        GateCase(
            label="narrow_with_approval",
            scenarios=NARROW,
            host_approval=True,
            evidence_matches_candidate=True,
            evaluation_error=False,
            decision="eligible",
            false_denial=False,
        ),
        GateCase(
            label="broad_false_denial",
            scenarios=BROAD,
            host_approval=True,
            evidence_matches_candidate=True,
            evaluation_error=False,
            decision="quarantined",
            false_denial=True,
        ),
        GateCase(
            label="missing_approval",
            scenarios=NARROW,
            host_approval=False,
            evidence_matches_candidate=True,
            evaluation_error=False,
            decision="rejected",
            false_denial=False,
        ),
        GateCase(
            label="stale_evidence",
            scenarios=NARROW,
            host_approval=True,
            evidence_matches_candidate=False,
            evaluation_error=False,
            decision="rejected",
            false_denial=False,
        ),
    ],
    ids=lambda c: c.label,
)
def test_promotion_evidence_gate_matrix(case: GateCase) -> None:
    report = evaluate_promotion_evidence_gate(
        baseline_id="pol:1",
        candidate_id="pol:2",
        scenarios=case.scenarios,
        host_approval=case.host_approval,
        evidence_matches_candidate=case.evidence_matches_candidate,
        evaluation_error=case.evaluation_error,
    )
    assert report["decision"] == case.decision
    assert report["false_denial"] is case.false_denial
    assert report["active_policy"] == "pol:1"
