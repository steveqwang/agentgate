# agentgate

[![CI](https://github.com/steveqwang/agentgate/actions/workflows/ci.yml/badge.svg)](https://github.com/steveqwang/agentgate/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**A policy-enforcing MCP gateway.** Point it at any OpenAPI service and it exposes the API to AI agents as [Model Context Protocol](https://modelcontextprotocol.io) tools, with role-based access, human approval for risky calls, rate limits and an audit trail.

Giving an agent your API is easy. Giving it your API *safely* is the hard part:

- A support agent should be able to look up orders, **not refund them**.
- A refund should go through, but **only after a human signs off**, and only the exact refund that was approved.
- The upstream API key should **never reach the model's context**.
- When something goes wrong, you need to know **who called what, with which arguments, and who approved it**.

agentgate puts one choke point between the agent and the API, where all of that is enforced.

```mermaid
flowchart LR
    A["Agent<br/>(Claude, any MCP client)"] -- MCP --> G
    subgraph G["agentgate"]
        direction TB
        V["validate args<br/>(JSON Schema)"] --> P["policy<br/>(RBAC + risk tiers)"]
        P --> R["rate limit"] --> H{"needs<br/>approval?"}
        H -- no --> X["execute"]
        H -- yes --> Q[("approval store")]
    end
    Human["Human approver"] -- "agentgate approvals approve" --> Q
    X -- "HTTP + injected credentials" --> U["Upstream API<br/>(OpenAPI)"]
    G -. every call .-> L[("audit log<br/>JSONL")]
```

## What it looks like

This is a real run against the example orders API: an `operator` agent over MCP stdio, plus a human approving from a separate terminal.

```text
agent  → list_orders {"customer": "acme"}
       ← ok: [{"id": 1001, ...}, {"id": 1003, ...}]

agent  → create_refund {"body": {"order_id": 1001, "amount": 20, "reason": "damaged"}}
       ← pending_approval: "'create_refund' needs human approval. Ask an operator to run
         `agentgate approvals approve 3fd5a16234c5`, then call this tool again with
         exactly the same arguments."

human  $ agentgate approvals list
         3fd5a16234c5  pending  2026-12-07 08:58:47  role=operator  create_refund
             args: {"body": {"amount": 20, "order_id": 1001, "reason": "damaged"}}
human  $ agentgate approvals approve 3fd5a16234c5
         3fd5a16234c5 approved by steve: create_refund

agent  → create_refund {"body": {"order_id": 1001, "amount": 20, "reason": "damaged"}}
       ← ok 200: {"id": 1, "order_id": 1001, "amount": 20.0, "reason": "damaged"}
```

An `analyst` agent connected to the same gateway sees only `list_orders` and `get_order`. The refund and cancel tools are not in its tool list at all.

## Features

| | |
|---|---|
| **OpenAPI → MCP** | Every operation becomes a tool with a flat, validated JSON Schema input. Local `$ref`s are resolved, including recursive ones. |
| **RBAC** | Roles combine `allow` / `deny` glob patterns with a `max_risk` ceiling. Deny beats allow, and the default is closed. Tools a role can't call are **hidden** from it. |
| **Risk tiers** | `read` / `write` / `destructive` are inferred from the HTTP method. Override per operation with `x-agentgate-risk`, for example for a POST that only reads. |
| **Human-in-the-loop** | Approvals are bound to a hash of the **exact arguments**, are **single-use**, expire, and a denial is **sticky**: the agent can't re-ask its way past it. |
| **Credential isolation** | Upstream auth is injected by the gateway from the environment. `Authorization`-style headers are stripped from tool schemas, so the model can't see or override them. |
| **Safe retries** | Transient failures (429, 5xx, connection errors) are retried with jittered backoff, but **only for idempotent methods**. A POST is never retried. |
| **Rate limits** | Token bucket per (role, tool), with per-tool overrides. |
| **Audit log** | One JSONL line per call: role, tool, redacted args, outcome, status, approval id, latency. |
| **Context hygiene** | Large upstream responses are truncated before they reach the model. |

## Quickstart

```bash
pip install -e ".[example]"

# 1. Start the example upstream API
export ORDERS_API_TOKEN=demo-token
uvicorn examples.orders_api:app --port 8000

# 2. See what each role gets
agentgate tools -c examples/gateway.yaml --role operator --all
#   list_orders    GET    read        allow     /orders
#   get_order      GET    read        allow     /orders/{order_id}
#   cancel_order   DELETE destructive approval  /orders/{order_id}
#   create_refund  POST   write       approval  /refunds
```

### Connect an MCP client

Claude Desktop, Claude Code and other MCP clients launch the gateway as a subprocess.

> **Note:** MCP clients pass only a minimal environment to stdio servers. Put upstream credentials in the client's `env` block, or the gateway fails closed with `environment variable ORDERS_API_TOKEN is not set`.

```json
{
  "mcpServers": {
    "orders": {
      "command": "agentgate",
      "args": ["serve", "-c", "/path/to/examples/gateway.yaml", "--role", "operator"],
      "env": { "ORDERS_API_TOKEN": "demo-token" }
    }
  }
}
```

### Review approvals

```bash
agentgate approvals list -c examples/gateway.yaml
agentgate approvals approve <id> -c examples/gateway.yaml
agentgate approvals deny <id> --reason "VIP customer, escalate" -c examples/gateway.yaml
```

## Configuration

`gateway.yaml` describes the upstream:

```yaml
upstream:
  spec: orders.openapi.json       # OpenAPI 3.x, JSON or YAML
  base_url: http://127.0.0.1:8000
  auth: { type: bearer, env: ORDERS_API_TOKEN }   # or { type: header, header: X-Api-Key, env: ... }
policy: policy.yaml
audit_log: .agentgate/audit.jsonl
approvals_db: .agentgate/approvals.db
```

`policy.yaml` describes who may do what:

```yaml
roles:
  viewer:   { allow: ["list_*", "get_*"], max_risk: read }
  operator: { allow: ["*"] }
  analyst:  { allow: ["*"], deny: ["*refund*"], max_risk: read }

approval:
  risks: [destructive]        # every DELETE needs a human
  tools: ["create_refund"]    # ...and so does moving money
  ttl_seconds: 3600
  wait_seconds: 0             # >0 blocks the call while waiting for a decision

rate_limits:
  default: { per_minute: 60 }
  tools:
    create_refund: { per_minute: 5, burst: 2 }

redact: [authorization, password, token, card_number]
```

## Design

The full write-up, with alternatives considered, is in [docs/design.md](docs/design.md). In short:

- **The core knows nothing about MCP.** `Gateway` is a plain async class, and `server.py` is a ~75-line adapter. The security logic is tested without a transport and survives SDK churn. The MCP Python SDK's 2.x release changed its server API while this project was being written.
- **Approvals are stateless for the agent.** The agent doesn't need a "check approval" tool or an extra parameter. It just retries the same call. Binding to the argument hash makes this safe.
- **SQLite for approvals** lets the gateway (an MCP stdio subprocess) and the approver's CLI (another process) share state without running a separate service.
- **One role per server process.** It matches the stdio model, where each client launches its own server. Multi-tenant HTTP with token → role mapping is on the roadmap.

## Development

```bash
pip install -e ".[dev,example]"
pytest          # 55 tests: policy, approvals, executor, gateway pipeline, MCP round-trip, CLI
ruff check . && ruff format --check .
```

## Roadmap

- [ ] Streamable HTTP transport with bearer token → role mapping
- [ ] Approval notifications (Slack / webhook) and a small web UI
- [ ] OpenTelemetry spans per tool call
- [ ] Argument-level policies, for example `create_refund` auto-approved under $50
- [ ] Response schema filtering (drop fields the role shouldn't see)

## License

MIT
