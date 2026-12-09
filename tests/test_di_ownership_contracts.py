"""Structural DI contracts: hook-selected classes and exact bound collaborators."""

from __future__ import annotations

from pathlib import Path

import pytest

from mechaharness.config import Settings
from mechaharness.project_coding import ProjectCodingConfig
from tests.support.di_binding_observations import (
    coding_binding_observation,
    compaction_binding_observation,
    reason_binding_observation,
    registry_binding_observation,
)


@pytest.mark.asyncio
async def test_coding_factories_honor_class_hooks_and_bound_filesystem(tmp_path: Path) -> None:
    assert await coding_binding_observation(tmp_path) == {
        "connection_class": "Connection",
        "api_base": "https://host.invalid",
        "client_class": "Client",
        "git_class": "Git",
        "same_filesystem": True,
        "read_content": "memory only",
        "read_failed": False,
    }


@pytest.mark.asyncio
async def test_reason_connection_uses_each_injectors_environment() -> None:
    assert await reason_binding_observation() == {
        "timeouts": [7.0, 11.0],
        "isolated_authorization": True,
    }


@pytest.mark.asyncio
async def test_cli_resolves_bound_compaction_strategy() -> None:
    assert await compaction_binding_observation() == {
        "same_strategy": True,
        "same_memory_strategy": True,
        "delivered_content": "injected",
    }


def test_registry_configuration_failure_is_not_a_default_catalog() -> None:
    assert registry_binding_observation() == {
        "configuration_rejected": True,
        "reason": "invalid catalog binding",
    }


def test_unknown_explicit_coding_family_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(KeyError, match="Unknown harness family"):
        ProjectCodingConfig(
            Settings(inference_backend="mock", harness_family="typo"), workspace=tmp_path
        )
