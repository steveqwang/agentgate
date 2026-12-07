"""Execute an operation against the upstream HTTP API."""

from __future__ import annotations

import asyncio
import json
import os
import random
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from agentgate.openapi import Operation

RETRYABLE_STATUS = frozenset({429, 502, 503, 504})


@dataclass(frozen=True)
class AuthConfig:
    """Credentials the gateway attaches to upstream requests. The agent never sees them."""

    type: str = "none"  # "none" | "bearer" | "header"
    env: str | None = None  # environment variable that holds the secret
    header: str = "Authorization"

    def headers(self) -> dict[str, str]:
        if self.type == "none":
            return {}
        if not self.env:
            raise ValueError(f"auth type {self.type!r} needs 'env'")
        secret = os.environ.get(self.env)
        if not secret:
            raise RuntimeError(f"environment variable {self.env} is not set")
        if self.type == "bearer":
            return {"Authorization": f"Bearer {secret}"}
        if self.type == "header":
            return {self.header: secret}
        raise ValueError(f"unknown auth type {self.type!r}")


@dataclass(frozen=True)
class Response:
    status: int
    body: Any
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class Executor:
    def __init__(
        self,
        base_url: str,
        auth: AuthConfig | None = None,
        *,
        timeout: float = 30.0,
        max_retries: int = 2,
        backoff_base: float = 0.5,
        max_response_chars: int = 20_000,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth = auth or AuthConfig()
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.max_response_chars = max_response_chars
        self._client = client or httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    def build_request(self, op: Operation, args: dict[str, Any]) -> httpx.Request:
        path = op.path
        query: dict[str, Any] = {}
        headers: dict[str, str] = {}
        for param in op.params:
            if param.name not in args:
                continue
            value = args[param.name]
            if param.location == "path":
                path = path.replace("{" + param.name + "}", quote(str(value), safe=""))
            elif param.location == "query":
                query[param.name] = value
            elif param.location == "header":
                headers[param.name] = str(value)
        # Gateway credentials go last, so tool input can never override them.
        headers.update(self.auth.headers())
        kwargs: dict[str, Any] = {"params": query, "headers": headers}
        if "body" in args and op.body_schema is not None:
            kwargs["json"] = args["body"]
        return self._client.build_request(op.method.upper(), self.base_url + path, **kwargs)

    async def execute(self, op: Operation, args: dict[str, Any]) -> Response:
        request = self.build_request(op, args)
        # Only retry requests that are safe to repeat. A retried POST can double-charge a card.
        attempts = 1 + (self.max_retries if op.idempotent else 0)
        last_error: Exception | None = None
        for attempt in range(attempts):
            if attempt:
                delay = self.backoff_base * (2 ** (attempt - 1))
                await asyncio.sleep(delay + random.uniform(0, delay / 2))
            try:
                resp = await self._client.send(request)
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                last_error = exc
                continue
            if resp.status_code in RETRYABLE_STATUS and attempt < attempts - 1:
                continue
            return self._wrap(resp)
        assert last_error is not None
        raise last_error

    def _wrap(self, resp: httpx.Response) -> Response:
        text = resp.text
        truncated = len(text) > self.max_response_chars
        if truncated:
            return Response(resp.status_code, text[: self.max_response_chars], truncated=True)
        try:
            body: Any = json.loads(text) if text else None
        except json.JSONDecodeError:
            body = text
        return Response(resp.status_code, body)
