"""Acceptance adapters for host DI boundaries; no production simulation verbs."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict

from mechaharness.cli_verb import CliProbe
from tests.support.di_binding_observations import (
    coding_binding_observation,
    compaction_binding_observation,
    reason_binding_observation,
    registry_binding_observation,
)
from tests.support.github_log_transport_cases import run_log_case
from tests.support.runtime_ownership_cases import run_runtime_case
from tests.support.subgraph_ownership_cases import run_subgraph_case

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


class RuntimeContractParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: Literal["runtime", "coding", "reason", "registry", "strategy", "http", "subgraph"]
    case: str = ""


class RuntimeContractProbe(CliProbe):
    name = "runtime_dependency_contract"
    params_model = RuntimeContractParams

    async def run(self, params, runtime):
        body = RuntimeContractParams.model_validate(params.model_dump())
        if body.domain == "coding":
            with TemporaryDirectory() as root:
                return await coding_binding_observation(Path(root))
        if body.domain == "reason":
            return await reason_binding_observation()
        if body.domain == "registry":
            return registry_binding_observation()
        if body.domain == "strategy":
            return await compaction_binding_observation()
        # Catalogued fixture identity only; no arbitrary filesystem paths.
        folder = {
            "runtime": "runtime_ownership",
            "http": "github_logs",
            "subgraph": "subgraph_ownership",
        }[body.domain]
        fixtures = {p.stem: p for p in (_FIXTURES / folder).glob("*.json")}
        case = json.loads(fixtures[body.case].read_text())
        if body.domain == "subgraph":
            return await run_subgraph_case(case)
        return await run_runtime_case(case) if body.domain == "runtime" else run_log_case(case)
