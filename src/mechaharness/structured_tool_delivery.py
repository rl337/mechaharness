"""Schema-aware tool-result delivery (MH-CTX-ATTR-01 S1).

Blind character prefix truncation can break JSON and erase late required
fields. This helper applies an optional budget, then fail-closes: broken
structured payloads are a disclosed deficit, never a silent success.
"""

from __future__ import annotations

import json
from typing import Any


def deliver_structured_tool_content(
    produced: Any,
    *,
    required_fields: list[str] | None = None,
    max_chars: int | None = None,
    observation_id: str = "obs:synthetic",
    structured: bool = True,
) -> dict[str, Any]:
    """Produce a model-facing tool payload with an omission/deficit report.

    Example:
        >>> deliver_structured_tool_content(
        ...     {"early": 1, "late": 2}, required_fields=["late"], max_chars=12,
        ... )["deficit"]
        True
    """
    fields = [str(f) for f in (required_fields or [])]
    if isinstance(produced, (dict, list)):
        produced_text = json.dumps(produced, separators=(",", ":"), ensure_ascii=False)
    else:
        produced_text = str(produced if produced is not None else "")

    truncated = False
    delivered_text = produced_text
    if max_chars is not None and len(produced_text) > int(max_chars):
        delivered_text = produced_text[: int(max_chars)] + "…"
        truncated = True

    omitted_fields: list[str] = []
    payload_valid: bool | None = None
    deficit = False
    incomplete = False

    if structured:
        try:
            delivered_obj = json.loads(delivered_text)
            payload_valid = True
            if isinstance(delivered_obj, dict):
                for field in fields:
                    if field not in delivered_obj:
                        omitted_fields.append(field)
            elif fields:
                omitted_fields.extend(fields)
            if omitted_fields:
                deficit = True
                incomplete = True
        except json.JSONDecodeError:
            payload_valid = False
            deficit = True
            incomplete = True
            omitted_fields = list(fields)
    else:
        payload_valid = None
        if truncated:
            incomplete = True

    delivery_ok = (not deficit) and (payload_valid is not False)
    return {
        "observation_id": observation_id,
        "produced_chars": len(produced_text),
        "delivered_chars": len(delivered_text),
        "delivered_content": delivered_text,
        "truncated": truncated,
        "payload_valid": payload_valid,
        "omitted_fields": omitted_fields,
        "deficit": deficit,
        "incomplete": incomplete,
        "silent_truncate": False,
        "delivery_ok": delivery_ok,
    }
