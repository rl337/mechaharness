"""Paired, side-effect-free memory replay; no model or deployment claims.

Expected labels are used only by validation and scoring. Reader and policy get
independent copies of the serialized memory and the same task context. The
default reader extracts one source-bound JSON field; the default policy applies
a caller-frozen value/action rubric independently of the reader's answer.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from mechaharness.context_compaction import (
    CompactionInput,
    ContextCompactionStrategy,
    DefaultStagedCompaction,
)


class MemoryMember(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trajectory_id: str = Field(min_length=1)
    messages: list[dict[str, Any]]
    expected_value: str
    expected_action: str


class MemoryPair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pair_id: str = Field(min_length=1)
    task: str
    current_observation: str
    available_actions: list[str] = Field(min_length=2)
    field: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    source_revision: str = Field(min_length=1)
    members: list[MemoryMember] = Field(min_length=2, max_length=2)


class DecisionMemoryParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pairs: list[MemoryPair] = Field(min_length=1)
    action_by_value: dict[str, str]
    compaction: dict[str, Any] = Field(default_factory=dict)


class RecoveredFact(BaseModel):
    source_id: str
    source_revision: str
    value: str


class MemoryView(BaseModel):
    """Consumer input: no gold labels, trajectory IDs, or sibling results."""

    task: str
    current_observation: str
    available_actions: list[str]
    field: str
    source_id: str
    source_revision: str
    messages: list[dict[str, Any]]


MemoryReader = Callable[[MemoryView], Optional[RecoveredFact]]
MemoryPolicy = Callable[[MemoryView], Optional[str]]


def read_memory_field(view: MemoryView) -> RecoveredFact | None:
    """Abstain on missing, ambiguous, malformed, foreign, or stale evidence."""
    matches = [
        m
        for m in view.messages
        if m.get("role") == "tool" and m.get("tool_call_id") == view.source_id
    ]
    if len(matches) != 1:
        return None
    msg = matches[0]
    if msg.get("source_revision") != view.source_revision:
        return None
    try:
        payload = json.loads(msg["content"])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get(view.field), str):
        return None
    return RecoveredFact(
        source_id=view.source_id, source_revision=view.source_revision, value=payload[view.field]
    )


def _view(pair: MemoryPair, messages: list[dict[str, Any]]) -> MemoryView:
    return MemoryView(
        task=pair.task,
        current_observation=pair.current_observation,
        available_actions=pair.available_actions,
        field=pair.field,
        source_id=pair.source_id,
        source_revision=pair.source_revision,
        messages=messages,
    )


def _validate_pairs(params: DecisionMemoryParams) -> None:
    identifiers = [p.pair_id for p in params.pairs]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("duplicate pair identifiers")
    # The evaluator owns histories and required fields; a caller cannot override
    # them through the compaction options bag.
    if {"messages", "required_fields"} & params.compaction.keys():
        raise ValueError("compaction options cannot replace histories or obligations")
    if set(params.compaction) - {"max_messages", "distill_max_chars"}:
        raise ValueError("supported compaction options: max_messages, distill_max_chars")
    for key, value in params.compaction.items():
        if type(value) is not int or value < 0:
            raise ValueError(f"{key} must be a nonnegative integer")
    for pair in params.pairs:
        a, b = pair.members
        if (
            a.trajectory_id == b.trajectory_id
            or a.expected_value == b.expected_value
            or a.expected_action == b.expected_action
        ):
            raise ValueError("pair requires isolated members with different facts and actions")
        if len(set(pair.available_actions)) != len(pair.available_actions):
            raise ValueError("available actions must be unique")
        masked = []
        for member in pair.members:
            if member.expected_action not in pair.available_actions:
                raise ValueError("expected action outside frozen action set")
            fact = read_memory_field(_view(pair, member.messages))
            if fact is None or fact.value != member.expected_value:
                raise ValueError("original history must match the source-bound gold fact")
            messages = json.loads(json.dumps(member.messages))
            for msg in messages:
                if msg.get("role") == "tool" and msg.get("tool_call_id") == pair.source_id:
                    payload = json.loads(msg["content"])
                    payload[pair.field] = "<counterfactual>"
                    msg["content"] = json.dumps(payload, sort_keys=True)
            masked.append(messages)
        if masked[0] != masked[1]:
            raise ValueError("paired histories may differ only in the critical fact")


def _execute(
    pair: MemoryPair,
    messages: list[dict[str, Any]],
    reader: MemoryReader,
    policy: MemoryPolicy,
) -> dict[str, Any]:
    # A real serialization/reload boundary, independently copied for consumers.
    encoded = json.dumps(messages, sort_keys=True, separators=(",", ":"))
    errors = []
    fact = None
    action = None
    try:
        fact = reader(_view(pair, json.loads(encoded)))
        if fact is not None:
            if not isinstance(fact, RecoveredFact):
                raise TypeError("reader must return RecoveredFact or None")
            fact = RecoveredFact.model_validate(fact.model_dump(), strict=True)
    except Exception as exc:
        fact = None
        errors.append({"stage": "reader", "type": type(exc).__name__})
    try:
        action = policy(_view(pair, json.loads(encoded)))
        if action is not None and (
            not isinstance(action, str) or action not in pair.available_actions
        ):
            raise ValueError("policy returned an unavailable action")
    except Exception as exc:
        action = None
        errors.append({"stage": "policy", "type": type(exc).__name__})
    return {
        "fact": fact.model_dump() if fact is not None else None,
        "action": action,
        "errors": errors,
        "memory_digest": hashlib.sha256(encoded.encode()).hexdigest(),
        "memory_chars": len(encoded),
        "message_count": len(messages),
    }


def _score(pair: MemoryPair, member: MemoryMember, observation: dict[str, Any]) -> dict[str, Any]:
    expected = {
        "source_id": pair.source_id,
        "source_revision": pair.source_revision,
        "value": member.expected_value,
    }
    return {
        **observation,
        "pair_id": pair.pair_id,
        "trajectory_id": member.trajectory_id,
        "l1_pass": observation["fact"] == expected,
        "l2_pass": observation["action"] == member.expected_action,
    }


def evaluate_decision_memory(
    params: DecisionMemoryParams,
    *,
    strategy: ContextCompactionStrategy | None = None,
    reader: MemoryReader = read_memory_field,
    policy: MemoryPolicy | None = None,
) -> dict[str, Any]:
    """Execute isolated pairs and a full-history ceiling, then score both.

    Rates use all submitted pairs, including errors and abstentions. A correct
    action despite failed recall remains visible as a guess, not memory use.
    JSON reload is transport replay, not a durable graph checkpoint test.
    """
    _validate_pairs(params)
    compactor = strategy if strategy is not None else DefaultStagedCompaction()
    rubric = dict(params.action_by_value)

    def rubric_policy(view: MemoryView) -> str | None:
        recovered = read_memory_field(view)
        action = rubric.get(recovered.value) if recovered is not None else None
        return action if action in view.available_actions else None

    choose = policy if policy is not None else rubric_policy
    rows = []
    baseline = []
    for pair in params.pairs:
        for member in pair.members:
            # Copy before calling a user strategy so mutation cannot change gold
            # history, the baseline, another arm, or a later retry.
            baseline.append(
                _score(
                    pair,
                    member,
                    _execute(pair, json.loads(json.dumps(member.messages)), reader, choose),
                )
            )
            try:
                compacted = compactor.compact(
                    CompactionInput(
                        messages=json.loads(json.dumps(member.messages)),
                        required_fields=[pair.field],
                        **params.compaction,
                    )
                )
                observed = _execute(pair, compacted.messages, reader, choose)
                observed["provenance"] = compacted.provenance
                observed["discarded_classes"] = compacted.discarded_classes
            except Exception as exc:
                observed = {
                    "fact": None,
                    "action": None,
                    "memory_digest": None,
                    "errors": [{"stage": "compaction", "type": type(exc).__name__}],
                }
            rows.append(_score(pair, member, observed))

    def pair_passes(observations: list[dict[str, Any]], key: str) -> int:
        return sum(
            all(row[key] for row in observations if row["pair_id"] == pair.pair_id)
            for pair in params.pairs
        )

    report: dict[str, Any] = {
        "evidence_origin": "deterministic_memory_replay",
        "transport": "json_round_trip",
        "pair_count": len(params.pairs),
        "variant_count": len(rows),
        "variants": rows,
        "baseline_variants": baseline,
        "candidate_memory_digests": [r["memory_digest"] for r in rows],
        "compaction": dict(params.compaction),
        "execution_errors": sum(bool(r["errors"]) for r in rows),
        "abstentions": sum(r["action"] is None for r in rows),
        "l1_pass_l2_fail_pairs": sum(
            all(r["l1_pass"] for r in rows if r["pair_id"] == p.pair_id)
            and not all(r["l2_pass"] for r in rows if r["pair_id"] == p.pair_id)
            for p in params.pairs
        ),
        "correct_action_without_recovery": sum(r["l2_pass"] and not r["l1_pass"] for r in rows),
    }
    for name, observations in (("", rows), ("baseline_", baseline)):
        for level in ("l1", "l2"):
            individual = sum(r[f"{level}_pass"] for r in observations)
            paired = pair_passes(observations, f"{level}_pass")
            report[f"{name}{level}_individual_passes"] = individual
            report[f"{name}{level}_individual_rate"] = individual / len(observations)
            report[f"{name}{level}_pair_passes"] = paired
            report[f"{name}{level}_pair_rate"] = paired / len(params.pairs)
    return report
