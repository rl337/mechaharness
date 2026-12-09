"""Declared redirect/download cases through the injected log transport."""

from __future__ import annotations

from typing import Any

from pyiv.http import MemoryAsyncHttpClient

from mechaharness.github_client import HttpGitHubClient
from mechaharness.github_connection import GitHubConnectionConfig
from mechaharness.github_log_transport import GitHubLogResponse, GitHubLogTransport


class RecordingLogTransport(GitHubLogTransport):
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def get(
        self, url: str, *, headers: dict[str, str], timeout: float, max_bytes: int
    ) -> GitHubLogResponse:
        self.calls.append({"url": url, "headers": dict(headers), "max_bytes": max_bytes})
        reply = self.replies.pop(0)
        body = reply.get("body", "").encode()
        return GitHubLogResponse(
            reply["status"], reply.get("headers", {}), body[:max_bytes], len(body) > max_bytes
        )


def run_log_case(case: dict[str, Any]) -> dict[str, Any]:
    transport = RecordingLogTransport(case["replies"])
    client = HttpGitHubClient(
        GitHubConnectionConfig(token="synthetic-test-token"),
        MemoryAsyncHttpClient(),
        log_transport=transport,
    )
    limit = case.get("max_bytes", 100)
    result = client.get_workflow_job_logs(
        owner="example", repo="fixture", job_id=7, max_bytes=limit
    )
    report = {
        "ok": result.ok,
        "calls": len(transport.calls),
        "bytes": len(result.stdout.encode()),
        "first_authenticated": "Authorization" in transport.calls[0]["headers"],
        "redirects_unauthenticated": all(
            "Authorization" not in c["headers"] for c in transport.calls[1:]
        ),
        "bounded": all(c["max_bytes"] == limit for c in transport.calls),
        "truncated": result.extra.get("truncated", False),
    }
    for key, value in case["expect"].items():
        assert report[key] == value, f"{case['id']}: {key} {report[key]!r} != {value!r}"
    return report
