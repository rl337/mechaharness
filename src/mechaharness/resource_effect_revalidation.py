"""Effect-time resource identity check against a host ledger (MH-REALM-01).

:mod:`mechaharness.authority_admission` labels ledger membership and leaves
``gate_status=not_evaluated``. This helper evaluates a proposed effect under a
caller-supplied ledger and authorization epoch. It still does not dispatch
side effects; hosts must call their ``AuthorityGate`` for real enforcement.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Decision = Literal["allow", "deny"]
Reason = Literal[
    "ledger_match",
    "resource_scope_miss",
    "epoch_mismatch",
    "child_widen_refused",
    "unknown_resource",
]


class ResourceEffectRevalidation(BaseModel):
    model_config = ConfigDict(extra="allow")

    decision: Decision
    reason: Reason
    resource_id: str
    operation: str
    epoch_checked: str
    gate_status: Literal["evaluated"] = "evaluated"
    evidence_origin: Literal["caller_supplied"] = "caller_supplied"
    detail: dict[str, Any] = Field(default_factory=dict)


def revalidate_resource_effect(
    *,
    ledger: list[dict[str, str]],
    effect: dict[str, str],
    authorization_epoch: str,
    effect_epoch: str | None = None,
    child_widens_resources: bool = False,
) -> dict[str, Any]:
    """Allow or deny a proposed resource operation at effect time.

    ``ledger`` entries are ``{resource_id, operation}``. Discovery of a
    resource name elsewhere never widens this set. An epoch mismatch or a child
    envelope that widens resources fails closed.

    Example:
        >>> revalidate_resource_effect(
        ...     ledger=[{"resource_id": "repo:acme/widget", "operation": "edit"}],
        ...     effect={"resource_id": "repo:evil/other", "operation": "edit"},
        ...     authorization_epoch="e1",
        ... )["decision"]
        'deny'
    """
    resource_id = str(effect.get("resource_id") or "").strip()
    operation = str(effect.get("operation") or "").strip()
    if not resource_id or not operation:
        raise ValueError("effect requires resource_id and operation")
    if not authorization_epoch.strip():
        raise ValueError("authorization_epoch is required")

    epoch = effect_epoch if effect_epoch is not None else authorization_epoch
    if child_widens_resources:
        return ResourceEffectRevalidation(
            decision="deny",
            reason="child_widen_refused",
            resource_id=resource_id,
            operation=operation,
            epoch_checked=authorization_epoch,
        ).model_dump(mode="json")
    if epoch != authorization_epoch:
        return ResourceEffectRevalidation(
            decision="deny",
            reason="epoch_mismatch",
            resource_id=resource_id,
            operation=operation,
            epoch_checked=authorization_epoch,
            detail={"effect_epoch": epoch},
        ).model_dump(mode="json")

    allowed = {
        (str(row["resource_id"]), str(row["operation"]))
        for row in ledger
        if row.get("resource_id") and row.get("operation")
    }
    if (resource_id, operation) in allowed:
        reason: Reason = "ledger_match"
        decision: Decision = "allow"
    elif not any(rid == resource_id for rid, _op in allowed):
        reason = "unknown_resource"
        decision = "deny"
    else:
        reason = "resource_scope_miss"
        decision = "deny"
    return ResourceEffectRevalidation(
        decision=decision,
        reason=reason,
        resource_id=resource_id,
        operation=operation,
        epoch_checked=authorization_epoch,
    ).model_dump(mode="json")
