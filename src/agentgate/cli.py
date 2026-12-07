"""Command-line interface.

agentgate serve     --config gateway.yaml --role operator   # MCP server over stdio
agentgate tools     --config gateway.yaml --role viewer     # what a role can see
agentgate approvals --config gateway.yaml list|approve|deny
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import getpass
import sys

from agentgate.approvals import ApprovalStore, Status
from agentgate.config import GatewayConfig
from agentgate.openapi import load_spec, parse_operations
from agentgate.policy import Policy, Verdict


def _cmd_serve(args: argparse.Namespace) -> int:
    from agentgate.server import serve_stdio

    config = GatewayConfig.load(args.config)
    asyncio.run(serve_stdio(config.build(args.role), config.name))
    return 0


def _cmd_tools(args: argparse.Namespace) -> int:
    config = GatewayConfig.load(args.config)
    policy = Policy.from_dict(config.policy)
    ops = parse_operations(load_spec(config.spec))
    marks = {Verdict.ALLOW: "allow", Verdict.REQUIRE_APPROVAL: "approval", Verdict.DENY: "deny"}
    width = max((len(op.name) for op in ops), default=10)
    for op in ops:
        decision = policy.decide(args.role, op)
        if decision.verdict is Verdict.DENY and not args.all:
            continue
        print(
            f"{op.name:<{width}}  {op.method.upper():<6} {op.risk.value:<11} "
            f"{marks[decision.verdict]:<8}  {op.path}"
        )
    return 0


def _fmt_time(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _cmd_approvals(args: argparse.Namespace) -> int:
    config = GatewayConfig.load(args.config)
    store = ApprovalStore(config.approvals_db)
    if args.action == "list":
        status = None if args.all else Status.PENDING
        rows = store.list(status)
        if not rows:
            print("no pending approvals" if status else "no approvals")
        for a in rows:
            print(f"{a.id}  {a.status.value:<9} {_fmt_time(a.created_at)}  role={a.role}  {a.tool}")
            print(f"    args: {a.args_preview}")
        return 0
    try:
        approval = store.decide(
            args.id, approve=args.action == "approve", by=args.by, reason=args.reason
        )
    except (KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{approval.id} {approval.status.value} by {approval.decided_by}: {approval.tool}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentgate", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def with_config(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--config", "-c", default="gateway.yaml", help="gateway config file")
        return p

    serve = with_config(sub.add_parser("serve", help="run the MCP server over stdio"))
    serve.add_argument("--role", required=True, help="policy role this server acts as")
    serve.set_defaults(func=_cmd_serve)

    tools = with_config(sub.add_parser("tools", help="show the tools a role can use"))
    tools.add_argument("--role", required=True)
    tools.add_argument("--all", action="store_true", help="include denied tools")
    tools.set_defaults(func=_cmd_tools)

    appr = sub.add_parser("approvals", help="review pending approvals")
    appr_sub = appr.add_subparsers(dest="action", required=True)
    # --config lives on each action so it works after the action name too.
    lst = with_config(appr_sub.add_parser("list"))
    lst.add_argument("--all", action="store_true", help="include decided approvals")
    for action in ("approve", "deny"):
        p = with_config(appr_sub.add_parser(action))
        p.add_argument("id")
        p.add_argument("--by", default=getpass.getuser())
        p.add_argument("--reason", default="")
    appr.set_defaults(func=_cmd_approvals)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
