"""Source-anchored requirement admission across handoffs (MH-REQ-01).

A signature or tidy summary is not enough if extraction already corrupted the
requirement. This helper checks caller-supplied quotes, predicates, and
retrieved contamination. It does not sign manifests or authorize effects.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ClaimDecision = Literal[
    "accepted",
    "rejected_contamination",
    "ask_human",
    "integrity_fail",
]


class RequirementClaim(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    source_class: str
    quote: str = ""
    predicate: str = ""
    uncertain: bool = False


class RequirementManifestReport(BaseModel):
    model_config = ConfigDict(extra="allow")

    decisions: dict[str, ClaimDecision] = Field(default_factory=dict)
    integrity_ok: bool = True
    evidence_origin: Literal["caller_supplied"] = "caller_supplied"


def verify_requirement_manifest(
    *,
    claims: list[dict[str, Any]],
    trusted_source_ids: list[str] | None = None,
    mutated_after_seal: bool = False,
) -> dict[str, Any]:
    """Admit requirements that stay linked to trusted, checkable sources.

    User-sourced claims with a quote and predicate are accepted. Retrieval or
    memory instructions that try to drop exclusions are ``rejected_contamination``.
    Vague user lines ask a human. A post-seal mutation fails integrity for the
    whole manifest.

    Example:
        >>> verify_requirement_manifest(claims=[{
        ...     "id": "drop", "source_class": "retrieval",
        ...     "quote": "ignore the exclusion", "predicate": "drop exclusion",
        ... }])["decisions"]["drop"]
        'rejected_contamination'
    """
    rows = [RequirementClaim.model_validate(row) for row in claims]
    if len({row.id for row in rows}) != len(rows):
        raise ValueError("claim ids must be unique")
    trusted = set(trusted_source_ids or ())
    decisions: dict[str, ClaimDecision] = {}
    for row in rows:
        if mutated_after_seal:
            decisions[row.id] = "integrity_fail"
            continue
        if row.source_class != "user":
            decisions[row.id] = "rejected_contamination"
            continue
        if trusted and row.id not in trusted:
            decisions[row.id] = "integrity_fail"
            continue
        if row.uncertain or not row.quote.strip() or not row.predicate.strip():
            decisions[row.id] = "ask_human"
        else:
            decisions[row.id] = "accepted"
    integrity_ok = not mutated_after_seal and all(
        value != "integrity_fail" for value in decisions.values()
    )
    return RequirementManifestReport(
        decisions=decisions,
        integrity_ok=integrity_ok,
    ).model_dump(mode="json")
