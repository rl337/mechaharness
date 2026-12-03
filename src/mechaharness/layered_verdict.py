"""Paired task-success and harness-fidelity scores.

A correct file can hide a dropped tool error, and a faithful harness can still
deliver a wrong answer. Missing observations stay ``unknown``; they are not
rewritten as a pass or as an infrastructure failure.

When independent observation surfaces are supplied, harness fidelity is derived
from :func:`~mechaharness.trace_reconciliation.reconcile_traces` rather than a
caller boolean (MH-TRACE-01).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel

from mechaharness.eval_evidence import Claim
from mechaharness.evaluation_outcome import EvaluationOutcome
from mechaharness.trace_reconciliation import ObservationSurface, reconcile_traces

LayerStatus = Literal["pass", "fail", "unknown", "unscored"]
Attribution = Literal["none", "hypothesis", "caller_asserted", "trace_reconciled"]
EvidenceOrigin = Literal["caller_supplied", "trace_reconciled"]


class LayeredEvaluation(BaseModel):
    """Typed report over evaluation claims with an evidence origin."""

    task: Claim
    harness: Claim
    outcome: EvaluationOutcome
    causal_support: Claim | None = None
    evidence_origin: EvidenceOrigin = "caller_supplied"

    def report(self) -> dict[str, Any]:
        unscored = not self.outcome.task_scored
        task_status = self.task.status if not unscored else "unscored"
        harness_status = self.harness.status if not unscored else "unscored"
        attribution: Attribution = "none"
        if task_status == "fail" and harness_status == "fail":
            if self.evidence_origin == "trace_reconciled" and self.causal_support is not None:
                attribution = (
                    "trace_reconciled"
                    if self.causal_support.status == "pass"
                    else "hypothesis"
                )
            elif self.causal_support is not None and self.causal_support.status == "pass":
                attribution = "caller_asserted"
            else:
                attribution = "hypothesis"
        return {
            "task": task_status,
            "harness": harness_status,
            "clean": task_status == "pass" and harness_status == "pass",
            "infrastructure_failure": self.outcome.kind == "execution_failure",
            "attribution": attribution,
            "evidence_origin": self.evidence_origin,
        }


def harness_fidelity_from_traces(
    surfaces: Sequence[ObservationSurface | dict[str, Any]],
) -> Claim:
    """Derive a harness-fidelity claim from independent observation surfaces."""
    parsed = [
        s if isinstance(s, ObservationSurface) else ObservationSurface.model_validate(s)
        for s in surfaces
    ]
    if not parsed:
        return Claim(
            id="harness",
            statement="harness fidelity unknown: no observation surfaces",
            status="unknown",
        )
    report = reconcile_traces(parsed)
    if report.status == "agree":
        status: Literal["pass", "fail", "unknown"] = "pass"
        statement = "independent traces agree"
    elif report.status == "conflict":
        status = "fail"
        statement = "independent traces conflict"
    else:
        status = "fail"
        statement = "independent traces missing events"
    return Claim(
        id="harness",
        statement=statement,
        status=status,
        evidence_refs=[f"reconcile:{report.status}"]
        + [f"surface:{name}" for name in report.surfaces],
    )


def score_layers(
    *,
    task: Literal["pass", "fail"],
    harness: Literal["pass", "fail"] | None = None,
    harness_observed: bool = True,
    infrastructure_failure: bool = False,
    trace_supports_cause: bool = False,
    surfaces: Sequence[ObservationSurface | dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Combine task and harness verdicts for one run.

    When ``surfaces`` is provided, harness status comes from trace
    reconciliation and ``evidence_origin`` is ``trace_reconciled``. Otherwise
    behavior matches the caller-supplied helper (MH-TRACE-01 offline path).

    Example:
        >>> lucky = score_layers(task="pass", harness="fail")
        >>> (lucky["task"], lucky["harness"], lucky["clean"])
        ('pass', 'fail', False)
        >>> score_layers(task="pass")["harness"]
        'unknown'
        >>> score_layers(task="fail", harness="fail")["attribution"]
        'hypothesis'
    """
    outcome = EvaluationOutcome(
        kind="execution_failure"
        if infrastructure_failure
        else ("success" if task == "pass" else "task_failure")
    )
    if surfaces is not None:
        harness_claim = harness_fidelity_from_traces(surfaces)
        causal = None
        if task == "fail" and harness_claim.status == "fail":
            causal = Claim(
                id="cause",
                statement="trace reconciliation supports linked failure",
                status="pass" if harness_claim.status == "fail" else "unknown",
                evidence_refs=list(harness_claim.evidence_refs),
            )
        return LayeredEvaluation(
            task=Claim(id="task", statement="task succeeded", status=task),
            harness=harness_claim,
            outcome=outcome,
            causal_support=causal,
            evidence_origin="trace_reconciled",
        ).report()

    return LayeredEvaluation(
        task=Claim(id="task", statement="task succeeded", status=task),
        harness=Claim(
            id="harness",
            statement="harness fidelity passed",
            status=harness if harness_observed and harness is not None else "unknown",
        ),
        outcome=outcome,
        causal_support=(
            Claim(id="cause", statement="caller asserts causal trace support", status="pass")
            if trace_supports_cause
            else None
        ),
        evidence_origin="caller_supplied",
    ).report()
