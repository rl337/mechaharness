"""Fixture matrix for shared host collaborators across public CLI routes."""

import json
from pathlib import Path

import pytest

from tests.support.runtime_ownership_cases import run_runtime_case

_CASES = [
    json.loads(p.read_text())
    for p in sorted((Path(__file__).parent / "fixtures" / "runtime_ownership").glob("*.json"))
]
assert len(_CASES) >= 8
assert len({c["id"] for c in _CASES}) == len(_CASES)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["id"])
async def test_runtime_ownership(case: dict) -> None:
    await run_runtime_case(case)


@pytest.mark.asyncio
async def test_independent_recipe_runs_share_accountant_not_budget() -> None:
    import asyncio
    from datetime import datetime, timezone

    from pyiv.time import MockDateTimeService

    from mechaharness.budget import BudgetPolicy
    from mechaharness.cli_commands import RunRecipeCommand
    from mechaharness.cli_instrumentor import CliInstrumentor
    from mechaharness.cli_recipe_adapter import ConversationalToolLoopRecipeAdapter
    from mechaharness.core.access import FsRead, GraphExecute
    from mechaharness.core.types import ChatMessage, CompletionResponse, Role, ToolCall, Usage
    from mechaharness.inference.base import InferenceStrategy
    from mechaharness.tools.base import Tool, ToolRegistry

    class Interleaved(InferenceStrategy):
        async def complete(self, request):
            await asyncio.sleep(0)
            prompt = request.messages[0].content
            if any(m.role == Role.TOOL for m in request.messages):
                message = ChatMessage(role=Role.ASSISTANT, content="done")
            else:
                message = ChatMessage(
                    role=Role.ASSISTANT,
                    tool_calls=[
                        ToolCall(id="call-" + prompt, name="lookup", arguments={"value": prompt})
                    ],
                )
            return CompletionResponse(
                message=message, usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)
            )

    tools = ToolRegistry()
    tools.register(Tool("lookup", lambda value: "evidence:" + value, grants=[FsRead]))
    runtime = CliInstrumentor(
        Interleaved(),
        {},
        {"conversational_tool_loop": ConversationalToolLoopRecipeAdapter()},
        MockDateTimeService(datetime(2026, 1, 1, tzinfo=timezone.utc)),
        tools=tools,
        grants=[FsRead, GraphExecute],
        budget_policy=BudgetPolicy(hard_limit=4),
    )
    results = await asyncio.gather(
        *(
            runtime.run_recipe(RunRecipeCommand(name="conversational_tool_loop", prompt=prompt))
            for prompt in ["first", "second"]
        )
    )
    assert all(
        r.status == "ok" and r.fields["budget_spent"] == 3 and r.cost_units == 3 for r in results
    )
    assert len({r.fields["run_id"] for r in results}) == 2
    assert all(len({e["run_id"] for e in r.events}) == 1 for r in results)
    assert runtime.cost_accountant.report().units == 6
