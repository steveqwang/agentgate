"""The gateway: the single choke point between an agent and an upstream API.

Every call goes through the same pipeline, and every outcome is audited:

    lookup -> validate args -> policy -> rate limit -> approval -> execute -> audit

The gateway knows nothing about MCP. ``agentgate.server`` adapts it to the protocol, so the
security-relevant logic can be tested without a transport, and survives SDK changes.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import jsonschema

from agentgate.approvals import ApprovalStore, Status, args_hash
from agentgate.audit import AuditLog, redact
from agentgate.executor import Executor
from agentgate.openapi import Operation
from agentgate.policy import Policy, Verdict
from agentgate.ratelimit import RateLimiter


class Outcome(StrEnum):
    OK = "ok"
    UPSTREAM_ERROR = "upstream_error"
    DENIED = "denied"
    INVALID_ARGS = "invalid_args"
    RATE_LIMITED = "rate_limited"
    PENDING_APPROVAL = "pending_approval"
    APPROVAL_DENIED = "approval_denied"
    UNKNOWN_TOOL = "unknown_tool"
    FAILED = "failed"


@dataclass(frozen=True)
class CallResult:
    outcome: Outcome
    message: str
    data: Any = None
    approval_id: str | None = None
    status_code: int | None = None

    @property
    def is_error(self) -> bool:
        return self.outcome is not Outcome.OK

    def to_text(self) -> str:
        payload: dict[str, Any] = {"outcome": self.outcome.value, "message": self.message}
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.approval_id:
            payload["approval_id"] = self.approval_id
        if self.data is not None:
            payload["data"] = self.data
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


@dataclass
class Gateway:
    operations: list[Operation]
    policy: Policy
    executor: Executor
    approvals: ApprovalStore
    audit: AuditLog
    role: str
    rate_limiter: RateLimiter = field(default_factory=RateLimiter)

    def __post_init__(self) -> None:
        self._by_name = {op.name: op for op in self.operations}

    def visible_tools(self) -> list[Operation]:
        """Tools this gateway's role may call (with or without approval)."""
        return [op for op in self.operations if self.policy.decide(self.role, op).visible]

    async def call(self, name: str, args: dict[str, Any] | None) -> CallResult:
        started = time.perf_counter()
        args = args or {}
        safe_args = redact(args, self.policy.redact_keys)
        result = await self._call(name, args)
        self.audit.record(
            role=self.role,
            tool=name,
            args=safe_args,
            outcome=result.outcome.value,
            status_code=result.status_code,
            approval_id=result.approval_id,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            message=None if result.outcome is Outcome.OK else result.message,
        )
        return result

    async def _call(self, name: str, args: dict[str, Any]) -> CallResult:
        op = self._by_name.get(name)
        if op is None:
            return CallResult(Outcome.UNKNOWN_TOOL, f"unknown tool {name!r}")

        decision = self.policy.decide(self.role, op)
        if decision.verdict is Verdict.DENY:
            return CallResult(Outcome.DENIED, decision.reason)

        try:
            jsonschema.validate(args, op.input_schema)
        except jsonschema.ValidationError as exc:
            where = "/".join(str(p) for p in exc.absolute_path) or "(root)"
            return CallResult(Outcome.INVALID_ARGS, f"invalid arguments at {where}: {exc.message}")

        limit = self.policy.rate_limit_for(op.name)
        if limit is not None:
            retry_after = self.rate_limiter.try_acquire((self.role, op.name), limit)
            if retry_after > 0:
                return CallResult(
                    Outcome.RATE_LIMITED, f"rate limit exceeded; retry in {retry_after:.1f}s"
                )

        approval_id = None
        if decision.verdict is Verdict.REQUIRE_APPROVAL:
            gate = await self._approval_gate(op, args)
            if isinstance(gate, CallResult):
                return gate
            approval_id = gate

        try:
            resp = await self.executor.execute(op, args)
        except Exception as exc:  # network failure after retries, missing credentials, ...
            return CallResult(
                Outcome.FAILED, f"{type(exc).__name__}: {exc}", approval_id=approval_id
            )
        message = f"{op.method.upper()} {op.path} -> {resp.status}"
        if resp.truncated:
            message += " (response truncated)"
        return CallResult(
            Outcome.OK if resp.ok else Outcome.UPSTREAM_ERROR,
            message,
            data=resp.body,
            approval_id=approval_id,
            status_code=resp.status,
        )

    async def _approval_gate(self, op: Operation, args: dict[str, Any]) -> str | CallResult:
        """Return the consumed approval id, or a result explaining why the call must wait."""
        digest = args_hash(op.name, args)
        consumed = self.approvals.consume(op.name, self.role, digest)
        if consumed:
            return consumed.id

        preview = json.dumps(redact(args, self.policy.redact_keys), sort_keys=True, default=str)
        pending = self.approvals.request(
            op.name, self.role, digest, preview, self.policy.approval_ttl_seconds
        )
        if pending.status is Status.PENDING and self.policy.approval_wait_seconds > 0:
            pending = await self.approvals.wait_for_decision(
                pending.id, self.policy.approval_wait_seconds
            )
        if pending.status is Status.APPROVED:
            consumed = self.approvals.consume(op.name, self.role, digest)
            if consumed:
                return consumed.id
        if pending.status is Status.DENIED:
            reason = f": {pending.reason}" if pending.reason else ""
            return CallResult(
                Outcome.APPROVAL_DENIED,
                f"a human denied this call{reason}",
                approval_id=pending.id,
            )
        return CallResult(
            Outcome.PENDING_APPROVAL,
            f"'{op.name}' needs human approval. Ask an operator to run "
            f"`agentgate approvals approve {pending.id}`, then call this tool again with "
            "exactly the same arguments.",
            approval_id=pending.id,
        )
