"""Thin MCP adapter over :class:`agentgate.gateway.Gateway`."""

from __future__ import annotations

from typing import Any

from mcp import types
from mcp.server.lowlevel.server import Server
from mcp.server.stdio import stdio_server

from agentgate.gateway import Gateway
from agentgate.openapi import Operation, Risk
from agentgate.policy import Verdict


def _annotations(op: Operation) -> types.ToolAnnotations:
    return types.ToolAnnotations(
        title=op.name.replace("_", " ").capitalize(),
        readOnlyHint=op.risk is Risk.READ,
        destructiveHint=op.risk is Risk.DESTRUCTIVE,
        idempotentHint=op.idempotent,
        openWorldHint=True,
    )


def _description(gateway: Gateway, op: Operation) -> str:
    text = op.description
    if gateway.policy.decide(gateway.role, op).verdict is Verdict.REQUIRE_APPROVAL:
        text += (
            "\n\nRequires human approval: the first call returns an approval id instead of "
            "running. Call again with identical arguments once a human has approved it."
        )
    return text


def build_server(gateway: Gateway, name: str = "agentgate") -> Server[Any]:
    async def list_tools(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=op.name,
                    description=_description(gateway, op),
                    inputSchema=op.input_schema,
                    annotations=_annotations(op),
                )
                for op in gateway.visible_tools()
            ]
        )

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        result = await gateway.call(params.name, params.arguments)
        return types.CallToolResult(
            content=[types.TextContent(text=result.to_text())],
            isError=result.is_error,
        )

    return Server(
        name,
        version="0.1.0",
        instructions=(
            "Tools are proxied through agentgate, which enforces role-based access, rate "
            "limits and human approval for risky operations. Every call is audited."
        ),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def serve_stdio(gateway: Gateway, name: str = "agentgate") -> None:
    server = build_server(gateway, name)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
