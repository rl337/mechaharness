"""Observable collaborator identity through Config and product methods."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pyiv.files import Filesystem, MemoryFilesystem
from pyiv.http import AsyncHttpClient, MemoryAsyncHttpClient
from pyiv.process import MemoryEnvironment

from mechaharness.cli_verb import resolve_cli_verbs
from mechaharness.coding_git import CodingGit, LocalProcessCodingGit
from mechaharness.config import Settings
from mechaharness.context_compaction import (
    CompactionInput,
    CompactionResult,
    ContextCompactionStrategy,
)
from mechaharness.core.types import ChatMessage, CompletionRequest, Role
from mechaharness.di import SettingsConfig, get_injector
from mechaharness.github_client import GitHubClient, HttpGitHubClient
from mechaharness.github_connection import GitHubConnectionConfig
from mechaharness.inference.base import InferenceStrategy
from mechaharness.project_coding import ProjectCodingConfig
from mechaharness.recipe_runner import resolve_registry
from mechaharness.tools.base import ToolRegistry


async def coding_binding_observation(root: Path) -> dict[str, Any]:
    fs = MemoryFilesystem()
    fs.write_text(str(root.resolve() / "memory.txt"), "memory only")

    class Connection(GitHubConnectionConfig):
        pass

    class Client(HttpGitHubClient):
        pass

    class Git(LocalProcessCodingGit):
        pass

    class Host(ProjectCodingConfig):
        def get_environment(self):
            return MemoryEnvironment({"MECHA_GITHUB_API_BASE": "https://host.invalid"})

        def get_filesystem(self):
            return fs

        def get_github_connection(self):
            return Connection

        def get_github_client(self):
            return Client

        def get_coding_git(self):
            return Git

    injector = get_injector(Host(Settings(inference_backend="mock"), workspace=root))
    result = (
        await injector.inject(ToolRegistry).get("read_file").invoke({"path": "memory.txt"}, "read")
    )
    return {
        "connection_class": type(injector.inject(GitHubConnectionConfig)).__name__,
        "api_base": injector.inject(GitHubConnectionConfig).api_base,
        "client_class": type(injector.inject(GitHubClient)).__name__,
        "git_class": type(injector.inject(CodingGit)).__name__,
        "same_filesystem": injector.inject(Filesystem) is fs,
        "read_content": result.content,
        "read_failed": result.is_error,
    }


async def reason_binding_observation() -> dict[str, Any]:
    timeouts = []
    authorizations = []

    class RecordingHttp(MemoryAsyncHttpClient):
        async def request(self, *args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return await super().request(*args, **kwargs)

    class Host(SettingsConfig):
        def __init__(self, env, http):
            self.env = env
            self.http = http
            super().__init__(Settings(inference_backend="openai_compat", api_key=None))

        def get_environment(self):
            return self.env

        def configure(self):
            super().configure()
            self.register_instance(AsyncHttpClient, self.http)

    for timeout, key in [(7, "first-synthetic"), (11, "second-synthetic")]:
        http = RecordingHttp()
        http.add(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        )
        strategy = get_injector(
            Host(
                MemoryEnvironment(
                    {"MECHA_HTTP_TIMEOUT_SECONDS": str(timeout), "OPENAI_API_KEY": key}
                ),
                http,
            )
        ).inject(InferenceStrategy)
        await strategy.complete(
            CompletionRequest(model="fixture", messages=[ChatMessage(role=Role.USER, content="hi")])
        )
        authorizations.append(http.requests[0].headers.get("Authorization") == f"Bearer {key}")
    return {"timeouts": timeouts, "isolated_authorization": all(authorizations)}


async def compaction_binding_observation() -> dict[str, Any]:
    class Custom(ContextCompactionStrategy):
        def compact(self, inp):
            return CompactionResult(messages=[{"role": "user", "content": "injected"}])

    strategy = Custom()

    class Host(SettingsConfig):
        def get_context_compaction_strategy(self):
            return strategy

    verbs = resolve_cli_verbs(Host(Settings(inference_backend="mock")))
    result = await verbs["context_compaction_staged"].run(CompactionInput(), None)
    return {
        "same_strategy": verbs["context_compaction_staged"].strategy is strategy,
        "same_memory_strategy": verbs["context_decision_memory"].strategy is strategy,
        "delivered_content": result["messages"][0]["content"],
    }


def registry_binding_observation() -> dict[str, Any]:
    class Invalid(SettingsConfig):
        def graph_template_classes(self):
            raise RuntimeError("invalid catalog binding")

    try:
        resolve_registry(config=Invalid)
    except RuntimeError as exc:
        return {"configuration_rejected": True, "reason": str(exc)}
    return {"configuration_rejected": False, "reason": "default fallback"}
