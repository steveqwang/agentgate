import json
from pathlib import Path

import pytest
import yaml

from agentgate.approvals import ApprovalStore
from agentgate.cli import main
from tests.conftest import POLICY, SPEC


@pytest.fixture
def config(tmp_path: Path) -> Path:
    (tmp_path / "spec.json").write_text(json.dumps(SPEC))
    cfg = {
        "upstream": {"spec": "spec.json", "base_url": "https://api.example.test"},
        "policy": POLICY,
        "approvals_db": "state/approvals.db",
        "audit_log": "state/audit.jsonl",
    }
    path = tmp_path / "gateway.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


def test_tools_lists_only_what_the_role_can_use(config, capsys):
    assert main(["tools", "-c", str(config), "--role", "viewer"]) == 0
    out = capsys.readouterr().out
    assert "list_orders" in out
    assert "cancel_order" not in out


def test_approve_then_list(config, capsys):
    store = ApprovalStore(config.parent / "state" / "approvals.db")
    pending = store.request("cancel_order", "operator", "h", '{"order_id": "1"}', 60)

    assert main(["approvals", "approve", pending.id, "--by", "alice", "-c", str(config)]) == 0
    assert "approved by alice" in capsys.readouterr().out
    assert main(["approvals", "list", "--all", "-c", str(config)]) == 0
    assert pending.id in capsys.readouterr().out


def test_deciding_twice_is_an_error(config, capsys):
    store = ApprovalStore(config.parent / "state" / "approvals.db")
    pending = store.request("cancel_order", "operator", "h", "{}", 60)
    assert main(["approvals", "deny", pending.id, "-c", str(config)]) == 0
    assert main(["approvals", "approve", pending.id, "-c", str(config)]) == 1
    assert "already denied" in capsys.readouterr().err
