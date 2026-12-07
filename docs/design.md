# agentgate: design notes

## Problem

Agents become useful when they can act on real systems, and every real system already has an HTTP API. The easy integration is to hand the agent an API key and a tool per endpoint. That fails in predictable ways:

1. **Over-privilege.** The agent can call every endpoint the key can, and the key is usually broad.
2. **No human in the loop** for actions that move money or delete data.
3. **Credential exposure.** Keys end up in prompts, tool arguments or logs.
4. **No accountability.** Nobody can say afterwards which agent did what, or who allowed it.
5. **Unsafe retries.** Generic HTTP retry logic will happily re-send a POST.

agentgate is a single choke point that addresses all five without changing the upstream API.

## Non-goals

- Not an API gateway for human traffic. Kong or Envoy already do that well.
- Not an agent framework. It is protocol-level infrastructure that any MCP client can use.
- Not a replacement for authorization in the upstream service. It is defense in depth for the agent path.

## Architecture

```
openapi.py   OpenAPI 3.x  ->  Operation (name, method, path, params, input_schema, risk)
policy.py    (role, Operation) -> Decision (allow | deny | require_approval)
ratelimit.py token bucket per (role, tool)
approvals.py SQLite-backed approval requests, bound to an args hash
executor.py  Operation + args -> HTTP request (credentials injected, safe retries)
audit.py     JSONL audit sink with recursive redaction
gateway.py   the pipeline: lookup -> validate -> policy -> rate limit -> approval -> execute -> audit
server.py    MCP adapter (list_tools / call_tool)
cli.py       serve | tools | approvals
```

The pipeline order is deliberate:

| Step | Why here |
|---|---|
| **Policy before validation** | A role that may not call a tool learns nothing about its schema from validation errors. |
| **Validation before rate limit** | Malformed calls don't burn the role's budget. They are the model's mistake, not real load. |
| **Rate limit before approval** | A looping agent cannot flood the human approval queue. |
| **Approval before execution** | Obviously. |
| **Audit after everything** | Exactly one record per call, whatever the outcome, including denials and unknown tools. |

## Key decisions

### 1. Tool inputs are flat

Path, query and header parameters are top-level properties, and the JSON body goes under `body`. The alternative, `{"path": {...}, "query": {...}, "body": {...}}`, mirrors HTTP but asks the model to understand HTTP. Flat inputs are what a model expects from a function. A parameter literally named `body` is rejected at load time rather than silently shadowed.

### 2. Denied tools are hidden, not just refused

`list_tools` only returns tools the role can call. Showing a tool and refusing it wastes context and invites the model to try to work around the refusal. A role that can't refund shouldn't know refunding is possible. Calls to hidden tools are still checked and refused, because hiding is not a security boundary on its own.

### 3. Risk tiers come from HTTP semantics, with an escape hatch

GET is read, DELETE is destructive, everything else is write. It is right most of the time and needs no configuration. Real APIs break the rule, for example `POST /search` or `POST /reports/export`, so `x-agentgate-risk` in the spec overrides it per operation. Roles carry a `max_risk` ceiling, so "read-only role" is one line instead of an allowlist that must be kept in sync with the API.

### 4. Approvals are stateless for the agent and bound to arguments

Options considered:

| Option | Problem |
|---|---|
| Block the tool call until a human decides | MCP clients time out, and holding a request open for minutes is fragile. Kept as an option (`wait_seconds`) for short, interactive approvals. |
| Return an id; add a `check_approval(id)` tool | The model must learn a protocol, and could check approval for one call and then execute another. |
| **Return an id; the agent retries the identical call** | Chosen. Nothing new for the model to learn: "ask a human, then call again". |

Safety comes from binding the approval to `sha256(tool, canonical-json(args))` and to the role:

- Approving "refund $20 on order 1001" does not authorize $2,000, or order 1002.
- Approvals are **single-use**. Consumption is an atomic transition from approved to consumed inside a `BEGIN IMMEDIATE` transaction, so two concurrent retries cannot both execute.
- Approvals **expire** (`ttl_seconds`), so stale approvals don't linger.
- **Denials are sticky** until expiry. Retrying a denied call returns the denial instead of opening a new request. Without this, an agent could re-ask until a tired human clicked approve.
- Repeated calls while pending reuse the same request, so the queue doesn't fill with duplicates.

### 5. SQLite for the approval store

The gateway usually runs as an MCP stdio subprocess owned by the client, and the approver uses a CLI in another terminal. They need shared, durable, concurrent-safe state. SQLite gives that with zero operations work. Each operation opens a short connection and an immediate transaction, which is plenty for human-speed approvals. A networked deployment would swap in Postgres behind the same `ApprovalStore` interface.

### 6. Credentials never touch the model

The upstream secret is read from the environment at request time and attached by the executor *after* the tool arguments are applied, so arguments cannot override it. `Authorization`, `Cookie`, `X-Api-Key` and `Proxy-Authorization` header parameters are removed from tool schemas at load time. `additionalProperties: false` means the model also can't smuggle such a header in. A missing credential fails closed with a clear error instead of sending an unauthenticated request.

### 7. Retry only what is safe to repeat

GET, HEAD, OPTIONS, PUT and DELETE are retried on 429, 502–504 and connection errors, with exponential backoff and jitter. POST and PATCH are never retried, because a timeout on `POST /refunds` doesn't tell you whether the refund happened. Supporting idempotency keys would allow safe POST retries; that is future work.

### 8. The core is transport-agnostic

`Gateway.call(name, args) -> CallResult` has no MCP types in it. This paid off during development: the MCP Python SDK moved to a new 2.x server API, and only the ~75-line adapter was affected. It also means the same pipeline can back an HTTP transport, or be embedded in-process in an agent framework.

### 9. Results are structured JSON, and policy outcomes are errors

Every result is JSON with an `outcome` field (`ok`, `denied`, `pending_approval`, ...) and is flagged `isError` unless the outcome is `ok`. Models handle "this didn't happen, here's why and what to do next" much better than an empty success or an opaque exception. The `pending_approval` message tells the model exactly what to say to the human and what to do afterwards.

## Threat model (summary)

| Threat | Mitigation |
|---|---|
| Agent calls an endpoint outside its job | RBAC allow/deny, `max_risk`, hidden tools |
| Prompt-injected agent tries a destructive call | Approval required; the human sees the exact redacted args |
| Agent swaps arguments after approval | Approval bound to the args hash |
| Agent replays an approval | Single-use, atomic consume |
| Agent badgers the approver | Sticky denials; rate limit sits before the approval queue |
| Credential exfiltration via prompts or logs | Injected server-side; stripped from schemas; redacted in audit and previews |
| Runaway loop hammering the API | Token-bucket rate limits per (role, tool) |
| Double-execution on retry | Non-idempotent methods are never retried |

Out of scope for v0.1: a compromised host running the gateway, malicious OpenAPI specs (only local `$ref`s are followed, as a first guard), and response-side data leakage. Response filtering is on the roadmap.

## Testing strategy

- **Unit tests** for spec parsing, policy evaluation, token bucket (with an injected clock), and the approval state machine (with an injected clock for expiry).
- **Pipeline tests** for `Gateway` with the upstream mocked by `respx`, covering the full approval lifecycle, redaction in both the audit log and the approval preview, fail-closed credentials, retries and truncation.
- **Protocol tests** through a real in-memory MCP client session.
- **Manual end-to-end** against `examples/orders_api.py`, with the gateway launched as a real stdio subprocess and approvals from the CLI in a separate process. This is the run shown in the README. It found two bugs that unit tests didn't: MCP clients strip the server's environment, and the CLI rejected `--config` after the subcommand.
