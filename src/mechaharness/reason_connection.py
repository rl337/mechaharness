"""Reason-provider connection defaults resolved through the host Environment."""

from __future__ import annotations

import math

from pyiv.process import Environment

from mechaharness.config import Settings


class ReasonConnectionConfig:
    """Owning injectable for reason credentials, endpoint and HTTP deadline.

    Explicit Settings values take precedence over credential fallbacks in the
    bound Environment. HTTP timeout is owned here, never added to Settings.
    """

    def __init__(
        self, settings: Settings, environment: Environment, *, timeout_seconds: float | None = None
    ) -> None:
        self.base_url = settings.base_url or "https://api.openai.com/v1"
        self.api_key = settings.api_key
        if self.api_key is None:
            self.api_key = (environment.get("OPENAI_API_KEY") or "").strip() or None
        raw = environment.get("MECHA_HTTP_TIMEOUT_SECONDS")
        self.timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(raw)
            if raw is not None and raw.strip()
            else 120.0
        )
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("MECHA_HTTP_TIMEOUT_SECONDS must be positive and finite")
