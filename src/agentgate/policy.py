"""Role-based access policy for tools.

Evaluation order for a (role, tool) pair:

1. Unknown role: deny.
2. A ``deny`` pattern matches: deny. Deny always beats allow.
3. No ``allow`` pattern matches: deny. The default is closed.
4. The tool's risk tier is above the role's ``max_risk``: deny.
5. The tool matches an approval rule: require human approval.
6. Otherwise: allow.

Tools a role cannot call are also hidden from that role's tool list. An agent should not
see, or try to reason about, tools it is not allowed to use.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import Any

from agentgate.openapi import Operation, Risk

_RISK_ORDER = {Risk.READ: 0, Risk.WRITE: 1, Risk.DESTRUCTIVE: 2}


class Verdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str

    @property
    def visible(self) -> bool:
        return self.verdict is not Verdict.DENY


@dataclass(frozen=True)
class Role:
    name: str
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    max_risk: Risk = Risk.DESTRUCTIVE


@dataclass(frozen=True)
class RateLimit:
    per_minute: float
    burst: int | None = None

    @property
    def capacity(self) -> int:
        return self.burst if self.burst is not None else max(1, int(self.per_minute))


@dataclass(frozen=True)
class Policy:
    roles: dict[str, Role]
    approval_risks: frozenset[Risk] = frozenset({Risk.DESTRUCTIVE})
    approval_tools: tuple[str, ...] = ()
    approval_ttl_seconds: int = 3600
    approval_wait_seconds: float = 0.0
    default_rate_limit: RateLimit | None = None
    tool_rate_limits: tuple[tuple[str, RateLimit], ...] = ()
    redact_keys: frozenset[str] = field(
        default_factory=lambda: frozenset({"password", "secret", "token", "api_key"})
    )

    def decide(self, role_name: str, op: Operation) -> Decision:
        role = self.roles.get(role_name)
        if role is None:
            return Decision(Verdict.DENY, f"unknown role {role_name!r}")
        if any(fnmatchcase(op.name, pat) for pat in role.deny):
            return Decision(Verdict.DENY, f"tool {op.name!r} is denied for role {role.name!r}")
        if not any(fnmatchcase(op.name, pat) for pat in role.allow):
            return Decision(Verdict.DENY, f"tool {op.name!r} is not allowed for role {role.name!r}")
        if _RISK_ORDER[op.risk] > _RISK_ORDER[role.max_risk]:
            return Decision(
                Verdict.DENY,
                f"tool {op.name!r} is {op.risk.value}; role {role.name!r} is limited to "
                f"{role.max_risk.value}",
            )
        if op.risk in self.approval_risks or any(
            fnmatchcase(op.name, pat) for pat in self.approval_tools
        ):
            return Decision(Verdict.REQUIRE_APPROVAL, f"{op.risk.value} operation needs approval")
        return Decision(Verdict.ALLOW, "allowed")

    def rate_limit_for(self, tool: str) -> RateLimit | None:
        for pattern, limit in self.tool_rate_limits:
            if fnmatchcase(tool, pattern):
                return limit
        return self.default_rate_limit

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Policy:
        roles_raw = data.get("roles") or {}
        if not roles_raw:
            raise ValueError("policy must define at least one role")
        roles = {
            name: Role(
                name=name,
                allow=tuple((spec or {}).get("allow", [])),
                deny=tuple((spec or {}).get("deny", [])),
                max_risk=Risk((spec or {}).get("max_risk", Risk.DESTRUCTIVE.value)),
            )
            for name, spec in roles_raw.items()
        }
        approval = data.get("approval") or {}
        limits = data.get("rate_limits") or {}
        default_limit = limits.get("default")
        kwargs: dict[str, Any] = {
            "roles": roles,
            "approval_risks": frozenset(
                Risk(r) for r in approval.get("risks", [Risk.DESTRUCTIVE.value])
            ),
            "approval_tools": tuple(approval.get("tools", [])),
            "approval_ttl_seconds": int(approval.get("ttl_seconds", 3600)),
            "approval_wait_seconds": float(approval.get("wait_seconds", 0)),
            "default_rate_limit": RateLimit(**default_limit) if default_limit else None,
            "tool_rate_limits": tuple(
                (pattern, RateLimit(**spec))
                for pattern, spec in (limits.get("tools") or {}).items()
            ),
        }
        if "redact" in data:
            kwargs["redact_keys"] = frozenset(k.lower() for k in data["redact"])
        return cls(**kwargs)
