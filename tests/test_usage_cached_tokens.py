"""Provider cache metering on Usage / OpenAI wire mapping."""

from __future__ import annotations

from mechaharness.core.types import Usage
from mechaharness.inference.openai_compat import _wire_usage_to_domain
from mechaharness.inference.openai_request import PreparedOpenAIRequest
from mechaharness.inference.openai_wire import OpenAIUsage


def test_usage_event_payload_includes_cached_tokens() -> None:
    payload = Usage(prompt_tokens=10, completion_tokens=2, total_tokens=12, cached_tokens=7)
    assert payload.event_payload()["cached_tokens"] == 7


def test_wire_usage_lifts_prompt_tokens_details() -> None:
    usage = OpenAIUsage.model_validate(
        {
            "prompt_tokens": 20,
            "completion_tokens": 3,
            "total_tokens": 23,
            "prompt_tokens_details": {"cached_tokens": 11},
        }
    )
    domain = _wire_usage_to_domain(usage)
    assert domain.cached_tokens == 11


def test_prepared_request_diagnostics_observe_cache_counter() -> None:
    prepared = PreparedOpenAIRequest(body={"model": "m"}, omitted_fields=())
    diag = prepared.diagnostics(cached_tokens=4)
    assert diag["provider_cache_observed"] is True
    assert diag["cached_tokens"] == 4
