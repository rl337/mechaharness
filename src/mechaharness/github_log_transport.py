"""Injectable, bounded HTTP edge for GitHub's authenticated log redirects.

pyiv AsyncHttpClient cannot request no-redirect behavior. This separate transport
is explicitly bound by ProjectCodingConfig; hosts restricting network access must
bind this edge as well as AsyncHttpClient. It never follows redirects itself.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GitHubLogResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    truncated: bool = False


class GitHubLogTransport(ABC):
    @abstractmethod
    def get(
        self, url: str, *, headers: dict[str, str], timeout: float, max_bytes: int
    ) -> GitHubLogResponse:
        """Return at most max_bytes, without following redirects."""


class UrllibGitHubLogTransport(GitHubLogTransport):
    def get(
        self, url: str, *, headers: dict[str, str], timeout: float, max_bytes: int
    ) -> GitHubLogResponse:
        if max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")

        response = self._open(url, headers=headers, timeout=timeout)
        with response:
            body = response.read(max_bytes + 1)
            return GitHubLogResponse(
                int(response.getcode()),
                dict(response.headers.items()),
                body[:max_bytes],
                len(body) > max_bytes,
            )

    def _open(self, url: str, *, headers: dict[str, str], timeout: float) -> Any:
        target = urllib.parse.urlsplit(url)
        if (
            target.scheme not in {"http", "https"}
            or not target.hostname
            or target.username is not None
            or target.password is not None
        ):
            raise ValueError("log transport requires an HTTP URL without embedded credentials")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(
                self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
            ) -> None:
                return None

        opener = urllib.request.build_opener(NoRedirect)
        request = urllib.request.Request(url, method="GET", headers=dict(headers))
        try:
            return opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc
