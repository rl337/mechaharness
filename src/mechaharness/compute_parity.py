"""Distinguish coordination benefit from extra inference compute (MH-PACE-01).

PACE-style comparisons need an independent sampled baseline at a declared
resource budget. Improvement over a single greedy pass is not evidence that
peer communication helped. This helper scores caller-supplied arm metrics; it
does not run models or meter providers.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ComparisonKind = Literal[
    "coordination_unproven",
    "comparison_finding",
    "incomparable",
    "no_improvement",
]


class ComputeArm(BaseModel):
    """One evaluated arm with declared and observed resources."""

    model_config = ConfigDict(extra="allow")

    name: str
    success: float
    tokens: int | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None
    samples: int | None = None
    peer_communication: bool = False


class ComputeParityReport(BaseModel):
    model_config = ConfigDict(extra="allow")

    comparison: ComparisonKind
    coordination_benefit_claimable: bool = False
    improvement_over_greedy: bool = False
    sampled_matches_or_beats_candidate: bool = False
    incomparable_dimensions: list[str] = Field(default_factory=list)
    evidence_origin: Literal["caller_supplied"] = "caller_supplied"


def compare_compute_parity(
    *,
    greedy: dict[str, Any],
    sampled: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Report whether a coordinating candidate beats a resource-matched sample.

    ``greedy`` is a single-pass arm, ``sampled`` an independent non-communicating
    aggregate under a declared budget, and ``candidate`` a communicating arm.
    Null resource fields are unknown — never treated as zero. When known resource
    vectors disagree on dominance, the comparison is ``incomparable``.

    Example:
        >>> compare_compute_parity(
        ...     greedy={"name": "A", "success": 0.5, "tokens": 100},
        ...     sampled={"name": "B", "success": 0.75, "tokens": 300},
        ...     candidate={
        ...         "name": "C", "success": 0.75, "tokens": 300,
        ...         "peer_communication": True,
        ...     },
        ... )["coordination_benefit_claimable"]
        False
    """
    arm_a = ComputeArm.model_validate(greedy)
    arm_b = ComputeArm.model_validate(sampled)
    arm_c = ComputeArm.model_validate(candidate)
    if arm_b.peer_communication:
        raise ValueError("sampled arm must not use peer communication")
    if not arm_c.peer_communication:
        raise ValueError("candidate arm must declare peer_communication")

    improvement = arm_c.success > arm_a.success
    incomparable = _incomparable_dimensions(arm_b, arm_c)
    resource_matched = not incomparable and _resources_cover(arm_b, arm_c)
    sampled_competes = resource_matched and arm_b.success >= arm_c.success

    if incomparable:
        kind: ComparisonKind = "incomparable"
        claimable = False
    elif not improvement:
        kind = "no_improvement"
        claimable = False
    elif sampled_competes:
        kind = "coordination_unproven"
        claimable = False
    elif resource_matched and arm_c.success > arm_b.success:
        # Baseline had at least the candidate's declared resources and lost.
        kind = "comparison_finding"
        claimable = True
    else:
        # Candidate may use more compute than sampled; not a parity claim.
        kind = "comparison_finding"
        claimable = False

    return ComputeParityReport(
        comparison=kind,
        coordination_benefit_claimable=claimable,
        improvement_over_greedy=improvement,
        sampled_matches_or_beats_candidate=sampled_competes,
        incomparable_dimensions=incomparable,
    ).model_dump(mode="json")


def _resource_fields(arm: ComputeArm) -> dict[str, float | None]:
    return {
        "tokens": float(arm.tokens) if arm.tokens is not None else None,
        "cost_usd": arm.cost_usd,
        "latency_ms": float(arm.latency_ms) if arm.latency_ms is not None else None,
        "samples": float(arm.samples) if arm.samples is not None else None,
    }


def _incomparable_dimensions(left: ComputeArm, right: ComputeArm) -> list[str]:
    """Dimensions where one arm is higher and another is lower."""
    lf = _resource_fields(left)
    rf = _resource_fields(right)
    higher_left: list[str] = []
    higher_right: list[str] = []
    for key, lv in lf.items():
        rv = rf[key]
        if lv is None or rv is None:
            continue
        if lv > rv:
            higher_left.append(key)
        elif rv > lv:
            higher_right.append(key)
    if higher_left and higher_right:
        return sorted(set(higher_left + higher_right))
    return []


def _resources_cover(baseline: ComputeArm, candidate: ComputeArm) -> bool:
    """True when baseline uses at least candidate's declared resources (known dims)."""
    bf = _resource_fields(baseline)
    cf = _resource_fields(candidate)
    saw = False
    for key, cv in cf.items():
        bv = bf[key]
        if cv is None and bv is None:
            continue
        if cv is None or bv is None:
            return False
        saw = True
        if bv < cv:
            return False
    return saw
