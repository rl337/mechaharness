"""Pre-effect revalidation of authority (MH-DOTS-02).

Authority captured at graph start, approval, or checkpoint time can be stale
when a consequential action actually runs. :func:`revalidate_before_effect`
rechecks the envelope expiry, the live authorization epoch, and the grants
immediately before an ``execute``-phase effect::

    >>> from mechaharness.capability_envelope import CapabilityEnvelope
    >>> from mechaharness.effect_revalidation import revalidate_before_effect
    >>> env = CapabilityEnvelope(
    ...     grants=["core:graph.execute"], authorization_epoch=2,
    ... )
    >>> revalidate_before_effect(envelope=env, live_authorization_epoch=2).ok
    True
    >>> revalidate_before_effect(envelope=env, live_authorization_epoch=3).reason
    'authorization_epoch_advanced:2!=3'
    >>> revalidate_before_effect(
    ...     envelope=env, required_grants=["core:net.http"],
    ... ).reason
    'envelope_grant_missing:core:net.http'
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

from pydantic import BaseModel

from mechaharness.capability_envelope import CapabilityEnvelope
from mechaharness.resource_effect_revalidation import revalidate_resource_effect


class EffectRevalidation(BaseModel):
    """Outcome of a pre-effect authority recheck."""

    ok: bool
    reason: str | None = None


def revalidate_before_effect(
    *,
    envelope: CapabilityEnvelope | None = None,
    required_grants: Sequence[object] = (),
    live_authorization_epoch: int | None = None,
    access_allows: Callable[[Sequence[object]], bool] | None = None,
    now: datetime | None = None,
    resource_ledger: Sequence[Mapping[str, str]] | None = None,
    resource_effect: Mapping[str, str] | None = None,
    resource_authorization_epoch: str | None = None,
    child_widens_resources: bool = False,
) -> EffectRevalidation:
    """Fail closed if authority lapsed between planning and the effect.

    When ``resource_effect`` and ``resource_ledger`` are both supplied, also
    bind the effect to a concrete resource identity (MH-REALM-01). Omitting
    either skips resource binding so existing callers stay unchanged.
    """
    if envelope is not None:
        issue = envelope.authority_issue(
            required_grants=required_grants,
            live_authorization_epoch=live_authorization_epoch,
            now=now,
        )
        if issue is not None:
            return EffectRevalidation(ok=False, reason=issue)
    if access_allows is not None and not access_allows(required_grants):
        return EffectRevalidation(ok=False, reason="access_revoked")
    if resource_effect is not None and resource_ledger is not None:
        epoch = resource_authorization_epoch
        if epoch is None and live_authorization_epoch is not None:
            epoch = str(live_authorization_epoch)
        if not epoch:
            epoch = "0"
        bound = revalidate_resource_effect(
            ledger=[dict(row) for row in resource_ledger],
            effect=dict(resource_effect),
            authorization_epoch=epoch,
            effect_epoch=None,
            child_widens_resources=child_widens_resources,
        )
        if bound["decision"] != "allow":
            return EffectRevalidation(
                ok=False, reason=f"resource_scope:{bound['reason']}"
            )
    return EffectRevalidation(ok=True)
