"""Coordination benefit vs extra compute (MH-PACE-01)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from mechaharness.compute_parity import compare_compute_parity


@dataclass(frozen=True)
class ParityCase:
    label: str
    greedy: dict
    sampled: dict
    candidate: dict
    comparison: str
    claimable: bool


@pytest.mark.parametrize(
    "case",
    [
        ParityCase(
            label="sampled_matches_candidate_at_equal_tokens",
            greedy={"name": "A", "success": 0.5, "tokens": 100},
            sampled={"name": "B", "success": 0.75, "tokens": 300},
            candidate={
                "name": "C",
                "success": 0.75,
                "tokens": 300,
                "peer_communication": True,
            },
            comparison="coordination_unproven",
            claimable=False,
        ),
        ParityCase(
            label="candidate_beats_resource_matched_sample",
            greedy={"name": "A", "success": 0.4, "tokens": 100},
            sampled={"name": "B", "success": 0.5, "tokens": 300},
            candidate={
                "name": "C",
                "success": 0.8,
                "tokens": 300,
                "peer_communication": True,
            },
            comparison="comparison_finding",
            claimable=True,
        ),
        ParityCase(
            label="candidate_uses_more_tokens_than_sample",
            greedy={"name": "A", "success": 0.4, "tokens": 100},
            sampled={"name": "B", "success": 0.5, "tokens": 200},
            candidate={
                "name": "C",
                "success": 0.8,
                "tokens": 400,
                "peer_communication": True,
            },
            comparison="comparison_finding",
            claimable=False,
        ),
        ParityCase(
            label="incomparable_token_vs_latency",
            greedy={"name": "A", "success": 0.4, "tokens": 100, "latency_ms": 50},
            sampled={
                "name": "B",
                "success": 0.5,
                "tokens": 400,
                "latency_ms": 20,
            },
            candidate={
                "name": "C",
                "success": 0.8,
                "tokens": 200,
                "latency_ms": 80,
                "peer_communication": True,
            },
            comparison="incomparable",
            claimable=False,
        ),
    ],
    ids=lambda c: c.label,
)
def test_compare_compute_parity_matrix(case: ParityCase) -> None:
    report = compare_compute_parity(
        greedy=case.greedy,
        sampled=case.sampled,
        candidate=case.candidate,
    )
    assert report["comparison"] == case.comparison
    assert report["coordination_benefit_claimable"] is case.claimable
    assert report["evidence_origin"] == "caller_supplied"
