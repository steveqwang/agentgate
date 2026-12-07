import httpx
import pytest
import respx

from agentgate.executor import AuthConfig, Executor
from tests.conftest import BASE_URL


def _op(operations, name):
    return next(op for op in operations if op.name == name)


@pytest.fixture
def executor():
    return Executor(BASE_URL, backoff_base=0, max_retries=2, client=httpx.AsyncClient())


@respx.mock
async def test_idempotent_requests_are_retried_on_transient_errors(executor, operations):
    route = respx.get(f"{BASE_URL}/orders").mock(
        side_effect=[httpx.Response(503), httpx.Response(429), httpx.Response(200, json=[])]
    )
    resp = await executor.execute(_op(operations, "list_orders"), {})
    assert resp.status == 200
    assert route.call_count == 3


@respx.mock
async def test_non_idempotent_requests_are_never_retried(executor, operations):
    route = respx.post(f"{BASE_URL}/refunds").respond(503)
    resp = await executor.execute(
        _op(operations, "create_refund"), {"body": {"order_id": "1", "amount": 1}}
    )
    assert resp.status == 503
    assert route.call_count == 1  # a retried POST could refund twice


@respx.mock
async def test_retries_give_up_and_return_the_last_response(executor, operations):
    route = respx.get(f"{BASE_URL}/orders").respond(503)
    resp = await executor.execute(_op(operations, "list_orders"), {})
    assert resp.status == 503
    assert route.call_count == 3


@respx.mock
async def test_query_and_body_are_mapped(executor, operations):
    get = respx.get(f"{BASE_URL}/orders", params={"customer": "acme"}).respond(200, json=[])
    post = respx.post(f"{BASE_URL}/refunds").respond(200, json={})
    await executor.execute(_op(operations, "list_orders"), {"customer": "acme"})
    await executor.execute(
        _op(operations, "create_refund"), {"body": {"order_id": "1", "amount": 2}}
    )
    assert get.called
    assert post.calls.last.request.content == b'{"order_id":"1","amount":2}'


def test_header_auth(monkeypatch):
    monkeypatch.setenv("KEY", "abc")
    assert AuthConfig(type="header", env="KEY", header="X-Api-Key").headers() == {
        "X-Api-Key": "abc"
    }
    assert AuthConfig().headers() == {}
    with pytest.raises(ValueError):
        AuthConfig(type="bearer").headers()
