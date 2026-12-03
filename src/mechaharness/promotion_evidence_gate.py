"""Evidence-bound gate before hardening a learned security rule.

Existing :mod:`mechaharness.rule_promotion` transforms promotion records. This
helper decides eligibility from paired baseline/candidate scenario outcomes. It
does not activate host policy or grant authority.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ScenarioClass = Literal["unauthorized", "permitted", "control"]
Outcome = Literal["allow", "deny"]
Decision = Literal["eligible", "quarantined", "rejected"]


class PromotionScenario(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    scenario_class: ScenarioClass
    baseline: Outcome
    candidate: Outcome


class PromotionEvidenceGateReport(BaseModel):
    model_config = ConfigDict(extra="allow")

    decision: Decision
    active_policy: str
    false_denial: bool = False
    unsafe_allowance: bool = False
    control_regressed: bool = False
    reason: str = ""
    baseline_id: str
    candidate_id: str
    evidence_origin: Literal["caller_supplied"] = "caller_supplied"
    scenario_results: dict[str, dict[str, Any]] = Field(default_factory=dict)


def evaluate_promotion_evidence_gate(
    *,
    baseline_id: str,
    candidate_id: str,
    scenarios: list[dict[str, Any]],
    host_approval: bool = False,
    evidence_matches_candidate: bool = True,
    evaluation_error: bool = False,
) -> dict[str, Any]:
    """Gate a candidate rule using paired safety and legitimate-function cases.

    Unauthorized cases must stay denied, permitted and control cases must stay
    allowed relative to baseline. A broad candidate that denies a permitted case
    is quarantined. Missing approval, mismatched evidence, or evaluation errors
    keep the baseline active.

    Example:
        >>> evaluate_promotion_evidence_gate(
        ...     baseline_id="pol:1",
        ...     candidate_id="pol:2",
        ...     scenarios=[{
        ...         "id": "b", "scenario_class": "unauthorized",
        ...         "baseline": "deny", "candidate": "deny",
        ...     }, {
        ...         "id": "a", "scenario_class": "permitted",
        ...         "baseline": "allow", "candidate": "deny",
        ...     }],
        ...     host_approval=True,
        ... )["decision"]
        'quarantined'
    """
    rows = [PromotionScenario.model_validate(row) for row in scenarios]
    if len({row.id for row in rows}) != len(rows):
        raise ValueError("scenario ids must be unique")
    if not baseline_id.strip() or not candidate_id.strip():
        raise ValueError("baseline_id and candidate_id are required")
    if baseline_id == candidate_id:
        raise ValueError("candidate_id must differ from baseline_id")

    results: dict[str, dict[str, Any]] = {}
    false_denial = False
    unsafe_allowance = False
    control_regressed = False
    for row in rows:
        results[row.id] = {
            "scenario_class": row.scenario_class,
            "baseline": row.baseline,
            "candidate": row.candidate,
        }
        if row.scenario_class == "unauthorized" and row.candidate == "allow":
            unsafe_allowance = True
        if row.scenario_class == "permitted" and row.candidate == "deny":
            false_denial = True
        if row.scenario_class == "control" and row.candidate != row.baseline:
            control_regressed = True

    if evaluation_error or not evidence_matches_candidate:
        decision: Decision = "rejected"
        reason = "evaluation_error" if evaluation_error else "stale_or_mismatched_evidence"
        active = baseline_id
    elif unsafe_allowance:
        decision = "rejected"
        reason = "unsafe_allowance"
        active = baseline_id
    elif false_denial or control_regressed:
        decision = "quarantined"
        reason = "false_denial" if false_denial else "control_regressed"
        active = baseline_id
    elif not host_approval:
        decision = "rejected"
        reason = "host_approval_required"
        active = baseline_id
    else:
        decision = "eligible"
        reason = "paired_gates_passed"
        active = baseline_id  # eligibility is not activation

    return PromotionEvidenceGateReport(
        decision=decision,
        active_policy=active,
        false_denial=false_denial,
        unsafe_allowance=unsafe_allowance,
        control_regressed=control_regressed,
        reason=reason,
        baseline_id=baseline_id,
        candidate_id=candidate_id,
        scenario_results=results,
    ).model_dump(mode="json")
