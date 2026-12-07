import pytest

from agentgate.approvals import ApprovalStore, Status, args_hash


@pytest.fixture
def clock():
    return [1000.0]


@pytest.fixture
def store(tmp_path, clock):
    return ApprovalStore(tmp_path / "a.db", clock=lambda: clock[0])


def test_hash_is_order_independent_and_argument_sensitive():
    assert args_hash("t", {"a": 1, "b": 2}) == args_hash("t", {"b": 2, "a": 1})
    assert args_hash("t", {"a": 1}) != args_hash("t", {"a": 2})
    assert args_hash("t", {"a": 1}) != args_hash("u", {"a": 1})


def test_repeat_requests_reuse_the_pending_approval(store):
    first = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    again = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    assert first.id == again.id
    assert len(store.list(Status.PENDING)) == 1


def test_approval_is_single_use(store):
    pending = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    store.decide(pending.id, approve=True, by="alice")
    assert store.consume("delete", "op", "h1").id == pending.id
    assert store.consume("delete", "op", "h1") is None
    assert store.get(pending.id).status is Status.CONSUMED


def test_approval_is_bound_to_role_and_arguments(store):
    pending = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    store.decide(pending.id, approve=True, by="alice")
    assert store.consume("delete", "op", "OTHER") is None
    assert store.consume("delete", "other-role", "h1") is None


def test_expired_approvals_cannot_be_decided_or_used(store, clock):
    pending = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    clock[0] += 61
    with pytest.raises(ValueError, match="expired"):
        store.decide(pending.id, approve=True, by="alice")
    assert store.request("delete", "op", "h1", "{}", ttl_seconds=60).id != pending.id


def test_decisions_are_final(store):
    pending = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    store.decide(pending.id, approve=False, by="alice", reason="no")
    with pytest.raises(ValueError, match="already denied"):
        store.decide(pending.id, approve=True, by="mallory")


async def test_wait_for_decision_times_out_while_pending(store):
    pending = store.request("delete", "op", "h1", "{}", ttl_seconds=60)
    result = await store.wait_for_decision(pending.id, timeout=0.05, poll_interval=0.01)
    assert result.status is Status.PENDING
