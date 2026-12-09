"""No-redirect transport ownership and bounded log retrieval."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.support.github_log_transport_cases import run_log_case

_CASES = [
    json.loads(p.read_text())
    for p in sorted((Path(__file__).parent / "fixtures" / "github_logs").glob("*.json"))
]
assert len(_CASES) >= 8
assert len({c["id"] for c in _CASES}) == len(_CASES)


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["id"])
def test_github_log_transport(case: dict) -> None:
    run_log_case(case)


@pytest.mark.parametrize("status", [200, 403])
def test_concrete_transport_reads_only_the_limit_plus_one(status: int) -> None:
    from io import BytesIO

    from mechaharness.github_log_transport import UrllibGitHubLogTransport

    sizes = []

    class Response(BytesIO):
        headers = {}

        def getcode(self):
            return status

        def read(self, size=-1):
            sizes.append(size)
            return super().read(size)

    class Controlled(UrllibGitHubLogTransport):
        def _open(self, url, *, headers, timeout):
            return Response(b"0123456789")

    result = Controlled().get("https://fixture.invalid", headers={}, timeout=1, max_bytes=3)
    assert sizes == [4]
    assert result.body == b"012" and result.truncated
    assert result.status == status
