"""Exposes the harness tools to a runtime over MCP (stdio).

Started by a runtime adapter as a child of its agent process. It reads which run and
which agent it serves from the environment, and passes every call to the tool executor.
"""
from __future__ import annotations

import json
import os

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from harness.context import AgentRef, RunContext
from harness.tools.executor import build_executor
from harness.tools.specs import tool_specs

SERVER_NAME = "bbtg"


def build_server(executor) -> Server:
    async def list_tools(context, params) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(name=spec.name, description=spec.description, input_schema=spec.input_schema)
                for spec in tool_specs(executor.policy, executor.agent)
            ]
        )

    async def call_tool(context, params) -> types.CallToolResult:
        # Tools block (commands, delegated sessions), so they run off the event loop.
        result = await anyio.to_thread.run_sync(executor.call, params.name, params.arguments or {})
        text = json.dumps(result, ensure_ascii=False)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])

    return Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)


def make_runtime(name: str):
    """A delegated session is started with the same runtime that serves this one. It is not the outermost one, so its
    agent CLI gets no process group of its own and stays in this server's. With claude that is the group of the run's
    agent, and ending that group ends it too. A runtime that starts groups of its own (kiro) has put this server into
    another one: there the adapter ends the descendants of its CLI by itself, whatever group they are in."""
    from harness.cli import make_runtime as by_name

    return by_name(name, os.environ.get("BBTG_MODEL") or None, outermost=False)


def missing_secret_names(expected: str, environ) -> list[str]:
    """Secret names the starting process could see but this one cannot."""
    return [name for name in expected.split(",") if name and not environ.get(name)]


async def serve() -> None:
    missing = missing_secret_names(os.environ.get("BBTG_SECRET_NAMES", ""), os.environ)
    if missing:
        raise SystemExit("refusing to start: secret values not visible here, so they could not be "
                         "masked: " + ", ".join(missing))
    ctx = RunContext.from_json(os.environ["BBTG_CTX"])
    agent = AgentRef.from_json(os.environ["BBTG_AGENT"])
    executor = build_executor(ctx, agent, make_runtime(os.environ.get("BBTG_RUNTIME", ctx.runtime_name)))
    server = build_server(executor)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(serve)
