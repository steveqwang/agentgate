import pytest

from agentgate.policy import Policy, RateLimit, Verdict
from agentgate.ratelimit import RateLimiter


def _decide(policy, operations, role, tool):
    return policy.decide(role, next(op for op in operations if op.name == tool)).verdict


@pytest.mark.parametrize(
    ("role", "tool", "verdict"),
    [
        ("viewer", "list_orders", Verdict.ALLOW),
        ("viewer", "export_report", Verdict.ALLOW),  # POST, but declared read-only
        ("viewer", "cancel_order", Verdict.DENY),  # not in allow list
        ("operator", "list_orders", Verdict.ALLOW),
        ("operator", "cancel_order", Verdict.REQUIRE_APPROVAL),  # destructive tier
        ("operator", "create_refund", Verdict.REQUIRE_APPROVAL),  # named in approval.tools
        ("analyst", "get_order", Verdict.ALLOW),
        ("analyst", "create_refund", Verdict.DENY),  # deny beats allow "*"
        ("analyst", "cancel_order", Verdict.DENY),  # above max_risk
        ("nobody", "list_orders", Verdict.DENY),  # unknown role
    ],
)
def test_decisions(policy, operations, role, tool, verdict):
    assert _decide(policy, operations, role, tool) is verdict


def test_policy_requires_roles():
    with pytest.raises(ValueError, match="at least one role"):
        Policy.from_dict({})


def test_tool_specific_rate_limit_wins_over_default():
    policy = Policy.from_dict(
        {
            "roles": {"r": {"allow": ["*"]}},
            "rate_limits": {
                "default": {"per_minute": 60},
                "tools": {"create_*": {"per_minute": 1}},
            },
        }
    )
    assert policy.rate_limit_for("create_refund") == RateLimit(per_minute=1)
    assert policy.rate_limit_for("list_orders") == RateLimit(per_minute=60)


def test_token_bucket_refills_over_time():
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    limit = RateLimit(per_minute=60, burst=2)  # 1 token/second
    key = ("role", "tool")
    assert limiter.try_acquire(key, limit) == 0
    assert limiter.try_acquire(key, limit) == 0
    wait = limiter.try_acquire(key, limit)
    assert wait == pytest.approx(1.0)
    now[0] += 1.0
    assert limiter.try_acquire(key, limit) == 0
