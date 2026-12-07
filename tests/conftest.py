from __future__ import annotations

from typing import Any

import httpx
import pytest

from agentgate.approvals import ApprovalStore
from agentgate.audit import AuditLog
from agentgate.executor import AuthConfig, Executor
from agentgate.gateway import Gateway
from agentgate.openapi import parse_operations
from agentgate.policy import Policy

BASE_URL = "https://api.example.test"

SPEC: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Orders", "version": "1"},
    "paths": {
        "/orders": {
            "get": {
                "operationId": "listOrders",
                "summary": "List orders",
                "parameters": [
                    {"name": "customer", "in": "query", "schema": {"type": "string"}},
                    {"name": "Authorization", "in": "header", "schema": {"type": "string"}},
                ],
            }
        },
        "/orders/{order_id}": {
            "parameters": [
                {"name": "order_id", "in": "path", "required": True, "schema": {"type": "string"}}
            ],
            "get": {"operationId": "getOrder", "summary": "Get one order"},
            "delete": {"operationId": "cancelOrder", "summary": "Cancel an order"},
        },
        "/refunds": {
            "post": {
                "operationId": "createRefund",
                "summary": "Refund an order",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Refund"}}
                    },
                },
            }
        },
        "/reports/export": {
            "post": {
                "operationId": "exportReport",
                "summary": "Export a report (read-only despite POST)",
                "x-agentgate-risk": "read",
            }
        },
    },
    "components": {
        "schemas": {
            "Refund": {
                "type": "object",
                "required": ["order_id", "amount"],
                "properties": {
                    "order_id": {"type": "string"},
                    "amount": {"type": "number", "exclusiveMinimum": 0},
                    "card_number": {"type": "string"},
                },
            }
        }
    },
}

POLICY: dict[str, Any] = {
    "roles": {
        "viewer": {"allow": ["list_*", "get_*", "export_*"], "max_risk": "read"},
        "operator": {"allow": ["*"]},
        "analyst": {"allow": ["*"], "deny": ["*refund*"], "max_risk": "read"},
    },
    "approval": {"risks": ["destructive"], "tools": ["create_refund"]},
    "rate_limits": {"tools": {"export_report": {"per_minute": 2, "burst": 2}}},
    "redact": ["card_number", "authorization"],
}


@pytest.fixture
def operations():
    return parse_operations(SPEC)


@pytest.fixture
def policy():
    return Policy.from_dict(POLICY)


@pytest.fixture
def make_gateway(operations, policy, tmp_path, monkeypatch):
    monkeypatch.setenv("UPSTREAM_TOKEN", "s3cret")
    created: list[Gateway] = []

    def factory(role: str = "operator", **executor_kwargs: Any) -> Gateway:
        executor = Executor(
            BASE_URL,
            AuthConfig(type="bearer", env="UPSTREAM_TOKEN"),
            backoff_base=0,
            client=httpx.AsyncClient(),
            **executor_kwargs,
        )
        gw = Gateway(
            operations=operations,
            policy=policy,
            executor=executor,
            approvals=ApprovalStore(tmp_path / "approvals.db"),
            audit=AuditLog(tmp_path / "audit.jsonl"),
            role=role,
        )
        created.append(gw)
        return gw

    return factory
