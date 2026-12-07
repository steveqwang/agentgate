"""Load a gateway from a single YAML config file.

Relative paths in the config are resolved against the config file's directory.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from agentgate.approvals import ApprovalStore
from agentgate.audit import AuditLog
from agentgate.executor import AuthConfig, Executor
from agentgate.gateway import Gateway
from agentgate.openapi import load_spec, parse_operations
from agentgate.policy import Policy


@dataclass(frozen=True)
class GatewayConfig:
    name: str
    spec: Path
    base_url: str
    policy: dict[str, Any]
    auth: AuthConfig
    audit_log: Path | None
    approvals_db: Path
    timeout: float
    max_retries: int
    max_response_chars: int

    @classmethod
    def load(cls, path: str | Path) -> GatewayConfig:
        path = Path(path)
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        root = path.parent

        def rel(p: str | None) -> Path | None:
            if p is None:
                return None
            candidate = Path(p)
            return candidate if candidate.is_absolute() else (root / candidate)

        policy = raw.get("policy")
        if isinstance(policy, str):
            policy = yaml.safe_load(rel(policy).read_text(encoding="utf-8"))  # type: ignore[union-attr]
        upstream = raw.get("upstream") or {}
        for key in ("spec", "base_url"):
            if key not in upstream:
                raise ValueError(f"config is missing upstream.{key}")
        return cls(
            name=raw.get("name", "agentgate"),
            spec=rel(upstream["spec"]),  # type: ignore[arg-type]
            base_url=upstream["base_url"],
            policy=policy or {},
            auth=AuthConfig(**(upstream.get("auth") or {})),
            audit_log=rel(raw.get("audit_log", ".agentgate/audit.jsonl")),
            approvals_db=rel(raw.get("approvals_db", ".agentgate/approvals.db")),  # type: ignore[arg-type]
            timeout=float(upstream.get("timeout", 30)),
            max_retries=int(upstream.get("max_retries", 2)),
            max_response_chars=int(upstream.get("max_response_chars", 20_000)),
        )

    def build(self, role: str) -> Gateway:
        policy = Policy.from_dict(self.policy)
        if role not in policy.roles:
            raise ValueError(
                f"role {role!r} is not defined in the policy ({', '.join(policy.roles)})"
            )
        return Gateway(
            operations=parse_operations(load_spec(self.spec)),
            policy=policy,
            executor=Executor(
                self.base_url,
                self.auth,
                timeout=self.timeout,
                max_retries=self.max_retries,
                max_response_chars=self.max_response_chars,
            ),
            approvals=ApprovalStore(self.approvals_db),
            audit=AuditLog(self.audit_log),
            role=role,
        )
