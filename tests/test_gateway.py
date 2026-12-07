"""End-to-end behaviour of the call pipeline, with the upstream API mocked by respx."""

import json

import httpx
import respx

from agentgate.gateway import Outcome
from tests.conftest import BASE_URL


@respx.mock
async def test_allowed_call_reaches_upstream_with_gateway_credentials(make_gateway):
    route = respx.get(f"{BASE_URL}/orders/A%2F1").respond(200, json={"id": "A/1"})
    gw = make_gateway("viewer")

    result = await gw.call("get_order", {"order_id": "A/1"})

    assert result.outcome is Outcome.OK
    assert result.data == {"id": "A/1"}
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer s3cret"  # injected, never from the agent


async def test_denied_tools_are_hidden_and_refused(make_gateway):
    gw = make_gateway("viewer")
    assert "cancel_order" not in {op.name for op in gw.visible_tools()}

    result = await gw.call("cancel_order", {"order_id": "1"})
    assert result.outcome is Outcome.DENIED


async def test_invalid_arguments_are_rejected_before_any_request(make_gateway):
    gw = make_gateway("operator")
    with respx.mock(assert_all_called=False) as mock:
        result = await gw.call("create_refund", {"body": {"order_id": "1", "amount": -5}})
        assert not mock.calls
    assert result.outcome is Outcome.INVALID_ARGS
    assert "body/amount" in result.message


async def test_unexpected_arguments_are_rejected(make_gateway):
    result = await make_gateway("viewer").call("list_orders", {"Authorization": "Bearer evil"})
    assert result.outcome is Outcome.INVALID_ARGS


@respx.mock
async def test_human_approval_flow(make_gateway):
    route = respx.delete(f"{BASE_URL}/orders/42").respond(200, json={"status": "cancelled"})
    gw = make_gateway("operator")

    # 1. First call is parked, not executed.
    first = await gw.call("cancel_order", {"order_id": "42"})
    assert first.outcome is Outcome.PENDING_APPROVAL
    assert first.approval_id
    assert not route.called

    # 2. Retrying before a decision does not create a second request.
    again = await gw.call("cancel_order", {"order_id": "42"})
    assert again.approval_id == first.approval_id

    # 3. A human approves out of band.
    gw.approvals.decide(first.approval_id, approve=True, by="alice")

    # 4. The approval does not cover different arguments.
    other = await gw.call("cancel_order", {"order_id": "43"})
    assert other.outcome is Outcome.PENDING_APPROVAL
    assert other.approval_id != first.approval_id

    # 5. The identical call now runs exactly once.
    done = await gw.call("cancel_order", {"order_id": "42"})
    assert done.outcome is Outcome.OK
    assert done.approval_id == first.approval_id
    assert route.call_count == 1

    # 6. The approval is spent; doing it again needs a new one.
    replay = await gw.call("cancel_order", {"order_id": "42"})
    assert replay.outcome is Outcome.PENDING_APPROVAL
    assert route.call_count == 1


async def test_denied_approval_is_reported_to_the_agent(make_gateway):
    gw = make_gateway("operator")
    pending = await gw.call("cancel_order", {"order_id": "7"})
    gw.approvals.decide(pending.approval_id, approve=False, by="alice", reason="VIP customer")

    result = await gw.call("cancel_order", {"order_id": "7"})
    assert result.outcome is Outcome.APPROVAL_DENIED
    assert "VIP customer" in result.message


@respx.mock
async def test_rate_limit(make_gateway):
    respx.post(f"{BASE_URL}/reports/export").respond(200, json={})
    gw = make_gateway("viewer")
    outcomes = [(await gw.call("export_report", {})).outcome for _ in range(3)]
    assert outcomes == [Outcome.OK, Outcome.OK, Outcome.RATE_LIMITED]


@respx.mock
async def test_upstream_errors_are_surfaced_not_raised(make_gateway):
    respx.get(f"{BASE_URL}/orders/9").respond(404, json={"detail": "not found"})
    result = await make_gateway("viewer").call("get_order", {"order_id": "9"})
    assert result.outcome is Outcome.UPSTREAM_ERROR
    assert result.status_code == 404
    assert result.is_error


async def test_unknown_tool(make_gateway):
    result = await make_gateway("operator").call("drop_database", {})
    assert result.outcome is Outcome.UNKNOWN_TOOL


@respx.mock
async def test_every_call_is_audited_with_secrets_redacted(make_gateway, tmp_path):
    respx.post(f"{BASE_URL}/refunds").respond(200, json={"id": 1})
    gw = make_gateway("operator")
    args = {"body": {"order_id": "1", "amount": 10, "card_number": "4111111111111111"}}

    pending = await gw.call("create_refund", args)
    gw.approvals.decide(pending.approval_id, approve=True, by="alice")
    await gw.call("create_refund", args)
    await gw.call("drop_database", {})

    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [e["outcome"] for e in lines] == ["pending_approval", "ok", "unknown_tool"]
    assert all("4111" not in json.dumps(e) for e in lines)
    assert lines[1]["args"]["body"]["card_number"] == "[REDACTED]"
    assert lines[1]["approval_id"] == pending.approval_id
    # The pending approval shown to the human is redacted too.
    assert "4111" not in gw.approvals.get(pending.approval_id).args_preview


async def test_missing_upstream_credentials_fail_closed(make_gateway, monkeypatch):
    gw = make_gateway("viewer")
    monkeypatch.delenv("UPSTREAM_TOKEN")
    result = await gw.call("list_orders", {})
    assert result.outcome is Outcome.FAILED
    assert "UPSTREAM_TOKEN" in result.message


@respx.mock
async def test_large_responses_are_truncated(make_gateway):
    respx.get(f"{BASE_URL}/orders").respond(200, text="x" * 500)
    result = await make_gateway("viewer", max_response_chars=100).call("list_orders", {})
    assert result.outcome is Outcome.OK
    assert len(result.data) == 100
    assert "truncated" in result.message


def test_result_text_is_json_for_the_model():
    from agentgate.gateway import CallResult

    text = CallResult(Outcome.OK, "GET /x -> 200", data={"a": 1}, status_code=200).to_text()
    assert json.loads(text) == {
        "outcome": "ok",
        "message": "GET /x -> 200",
        "status_code": 200,
        "data": {"a": 1},
    }


@respx.mock
async def test_network_errors_after_retries_are_reported(make_gateway):
    respx.get(f"{BASE_URL}/orders").mock(side_effect=httpx.ConnectError("refused"))
    result = await make_gateway("viewer").call("list_orders", {})
    assert result.outcome is Outcome.FAILED
    assert "ConnectError" in result.message
