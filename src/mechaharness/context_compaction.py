"""Staged, pluggable context compaction with discard provenance.

WalkingLabs L05 and frontier designs (Claude Code / Pi) describe staged
compaction: lossless prune, structured distill, then optional lossy summary
(https://walkinglabs.github.io/learn-harness-engineering/en/lectures/lecture-05-why-long-running-tasks-lose-continuity/,
https://walkinglabs.github.io/learn-harness-engineering/en/harness-designs/claude-code/).

MechaHarness provides a strategy ABC and a default staged pipeline::

    >>> from mechaharness.context_compaction import (
    ...     DefaultStagedCompaction, CompactionInput,
    ... )
    >>> strategy = DefaultStagedCompaction()
    >>> result = strategy.compact(CompactionInput(
    ...     messages=[
    ...         {"role": "user", "content": "a"},
    ...         {"role": "user", "content": "a"},
    ...         {"role": "assistant", "content": "long " * 50},
    ...     ]
    ... ))
    >>> "deduplicated" in result.discarded_classes
    True
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from copy import deepcopy
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mechaharness.structured_tool_delivery import deliver_structured_tool_content

CompactionStage = Literal["lossless", "distill", "lossy"]


class CompactionInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    messages: list[dict[str, Any]] = Field(default_factory=list)
    max_messages: int | None = Field(default=None, ge=0, strict=True)
    # Total characters in delivered content (not message-envelope metadata).
    max_chars: int | None = Field(default=None, ge=0, strict=True)
    # Tool-role JSON is validated before retention. Required-field loss is
    # disclosed out of band; malformed fragments are never retained.
    required_fields: list[str] = Field(default_factory=list)
    structured_tool_roles: list[str] = Field(default_factory=lambda: ["tool"])
    distill_max_chars: int = Field(default=200, ge=0, strict=True)


class CompactionResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    messages: list[dict[str, Any]] = Field(default_factory=list)
    stages_applied: list[CompactionStage] = Field(default_factory=list)
    discarded_classes: list[str] = Field(default_factory=list)
    provenance: dict[str, Any] = Field(default_factory=dict)


class ContextCompactionStrategy(ABC):
    @abstractmethod
    def compact(self, inp: CompactionInput) -> CompactionResult:
        raise NotImplementedError


class DefaultStagedCompaction(ContextCompactionStrategy):
    """Lossless dedupe → distill truncations → optional lossy drop of oldest."""

    def compact(self, inp: CompactionInput) -> CompactionResult:
        messages = deepcopy(inp.messages)
        stages: list[CompactionStage] = []
        discarded: list[str] = []
        deficits: list[dict[str, Any]] = []

        # Lossless: drop exact duplicate adjacent user contents
        deduped: list[dict[str, Any]] = []
        for msg in messages:
            if deduped and deduped[-1] == msg:
                discarded.append("deduplicated")
                continue
            deduped.append(msg)
        if len(deduped) != len(messages):
            stages.append("lossless")
        messages = deduped

        # Distill: schema-aware for structured tool roles; otherwise prefix.
        structured_roles = set(inp.structured_tool_roles)
        distilled: list[dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            role = str(msg.get("role") or "")
            if role in structured_roles and isinstance(content, str) and _looks_like_json(content):
                try:
                    produced = json.loads(content)
                except json.JSONDecodeError:
                    produced = content
                delivery = deliver_structured_tool_content(
                    produced,
                    required_fields=list(inp.required_fields),
                    max_chars=inp.distill_max_chars,
                    observation_id=str(msg.get("tool_call_id") or "obs:compact"),
                    structured=True,
                )
                if delivery["truncated"] or delivery["deficit"]:
                    discarded.append("truncated_content")
                if delivery["deficit"]:
                    discarded.append("structured_deficit")
                    deficits.append(
                        {
                            "observation_id": delivery["observation_id"],
                            "omitted_fields": delivery["omitted_fields"],
                            "payload_valid": delivery["payload_valid"],
                        }
                    )
                # Broken JSON is an out-of-band deficit, never a retained fragment.
                if delivery["payload_valid"]:
                    distilled.append({**msg, "content": delivery["delivered_content"]})
                continue
            if isinstance(content, str) and len(content) > inp.distill_max_chars:
                distilled.append({**msg, "content": content[: inp.distill_max_chars]})
                discarded.append("truncated_content")
            else:
                distilled.append(msg)
        if any(c in {"truncated_content", "structured_deficit"} for c in discarded):
            stages.append("distill")
        messages = distilled

        # Lossy: drop oldest beyond max_messages
        if inp.max_messages is not None and len(messages) > inp.max_messages:
            drop = len(messages) - inp.max_messages
            for msg in messages[:drop]:
                if inp.required_fields and msg.get("role") in structured_roles:
                    deficits.append(
                        {
                            "observation_id": msg.get("tool_call_id"),
                            "omitted_fields": list(inp.required_fields),
                            "reason": "message_budget",
                        }
                    )
            messages = messages[drop:]
            discarded.extend(["dropped_oldest"] * drop)
            stages.append("lossy")

        def content_chars(message: dict[str, Any]) -> int:
            value = message.get("content")
            if value is None:
                return 0
            return (
                len(value) if isinstance(value, str) else len(json.dumps(value, ensure_ascii=False))
            )

        if inp.max_chars is not None:
            remaining = inp.max_chars
            retained = []
            for msg in reversed(messages):
                size = content_chars(msg)
                if size <= remaining:
                    retained.append(msg)
                    remaining -= size
                    continue
                discarded.append("char_budget")
                stages.append("lossy")
                content = msg.get("content")
                if msg.get("role") in structured_roles:
                    deficits.append(
                        {
                            "observation_id": msg.get("tool_call_id"),
                            "omitted_fields": list(inp.required_fields),
                            "reason": "char_budget",
                        }
                    )
                elif remaining and isinstance(content, str):
                    retained.append({**msg, "content": content[:remaining]})
                    remaining = 0
            messages = list(reversed(retained))

        return CompactionResult(
            messages=messages,
            stages_applied=list(dict.fromkeys(stages)),
            discarded_classes=sorted(set(discarded)),
            provenance={
                "strategy": "default_staged",
                "structured_deficits": deficits,
                "delivered_chars": sum(content_chars(message) for message in messages),
                "max_chars": inp.max_chars,
                "delivery_complete": not deficits
                and not any(c != "deduplicated" for c in discarded),
            },
        )


def _looks_like_json(content: str) -> bool:
    stripped = content.lstrip()
    return stripped.startswith("{") or stripped.startswith("[")
