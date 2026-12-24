"""Manta Layers as a local MCP server on stdio: no window, no network port, one request at a time.

stdout carries the protocol only; logs go to stderr. Tools run on the main thread because Qt must.
"""
from __future__ import annotations

import base64
import json
import logging
import sys
from typing import Any

import mcp_types as types
from mcp.server.lowlevel.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from app import __version__

from .access import Access
from .errors import ToolError
from .tools import TOOLS, TOOLS_BY_NAME, dispatch

LOG = logging.getLogger("mantalayers.mcp")

INSTRUCTIONS = (
    "Local tools to inspect, compose and export Manta Layers (.manta) projects. Start with mantalayers_info, then "
    "mantalayers_inspect_project and mantalayers_list_layers. To edit: write operations (see "
    "mantalayers_describe_operations), mantalayers_plan_changes, look at mantalayers_render_preview with the same "
    "operations, show the user the plan, and only after their agreement call mantalayers_apply_changes with "
    "confirm=true. Projects are never modified: results are new files. Layers are designated by id, not by name."
)


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def build_server(access: Access) -> Server:
    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        tools = [
            types.Tool(
                name=tool.name,
                description=tool.description,
                input_schema=tool.input_schema(),
                annotations=types.ToolAnnotations(
                    read_only_hint=tool.permission == "read", destructive_hint=False,
                    idempotent_hint=tool.permission == "read", open_world_hint=False),
            )
            for tool in TOOLS
            if not (tool.permission == "write" and access.read_only)
        ]
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        try:
            result = dispatch(access, params.name, params.arguments or {})
        except ToolError as error:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=compact({"error": error.to_dict()}))], is_error=True)
        except Exception as error:  # noqa: BLE001 - the client gets a stable message, the log gets the traceback
            LOG.exception("tool %s failed", params.name)
            return types.CallToolResult(content=[types.TextContent(type="text", text=compact({"error": {
                "code": "internal", "message": f"Erreur inattendue ({type(error).__name__}) ; voir le journal."}}))],
                is_error=True)
        content: list[Any] = [types.TextContent(type="text", text=compact(result.data))]
        content += [types.ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type=mime)
                    for mime, data in result.images]
        return types.CallToolResult(content=content, structured_content=result.data)

    def input_schema(name: str) -> dict[str, Any] | None:
        tool = TOOLS_BY_NAME.get(name)
        return tool.input_schema() if tool else None

    return Server(
        "mantalayers",
        version=__version__,
        title="Manta Layers",
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=input_schema,
    )


async def serve(access: Access) -> None:
    server = build_server(access)
    async with stdio_server() as (read, write):
        # The protocol streams are already captured: anything printed by mistake (a library, Qt) goes to stderr.
        sys.stdout = sys.stderr
        await server.run(read, write, server.create_initialization_options(NotificationOptions()))
