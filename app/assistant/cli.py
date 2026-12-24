"""Command line of the assistant interface: serve over MCP (default), call a tool, list the tools.

``mantalayers-mcp [--allow-dir DIR ...]`` is what an MCP client starts. ``call`` runs exactly the code of the MCP
server (same validation, same folder policy): the output is the JSON the server would return.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from app import __version__

from .access import Access
from .errors import ToolError
from .tools import TOOLS, dispatch

ENV_INPUT, ENV_OUTPUT, ENV_BOTH = ("MANTALAYERS_MCP_INPUT_DIRS", "MANTALAYERS_MCP_OUTPUT_DIRS",
                                   "MANTALAYERS_MCP_ALLOWED_DIRS")
EXIT_CODES = {"invalid_input": 6, "permission_denied": 3, "not_found": 1, "conflict": 1}


def _from_environment(name: str) -> list[str]:
    return [part for part in os.environ.get(name, "").split(os.pathsep) if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--allow-dir", action="append", default=argparse.SUPPRESS, metavar="DIR",
                        help="folder for reading and writing")
    common.add_argument("--input-dir", action="append", default=argparse.SUPPRESS, metavar="DIR",
                        help="folder projects and images are read from")
    common.add_argument("--output-dir", action="append", default=argparse.SUPPRESS, metavar="DIR",
                        help="folder new files are written to")
    common.add_argument("--read-only", action="store_true", default=argparse.SUPPRESS,
                        help="never write, whatever the folders")
    parser = argparse.ArgumentParser(
        prog="mantalayers-mcp", parents=[common],
        description="Manta Layers MCP server (stdio) and command line. Without a folder option nothing is allowed.",
        epilog=f"Folders can also be set with {ENV_INPUT}, {ENV_OUTPUT} and {ENV_BOTH} (separated by ';').")
    parser.add_argument("--version", action="version", version=f"mantalayers-mcp {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.add_parser("serve", parents=[common], help="MCP server on stdio (default)")
    call = sub.add_parser("call", parents=[common], help="run one tool and print its JSON result")
    call.add_argument("tool")
    call.add_argument("--args", default="{}", help="arguments as JSON, or @file.json")
    tools = sub.add_parser("tools", parents=[common], help="list the tools")
    tools.add_argument("--schema", action="store_true", help="include the input schemas")
    return parser


def access_from(args: argparse.Namespace) -> Access:
    # Parent parsers share their actions, so defaults cannot be set on one parser only: read with getattr.
    both = [*getattr(args, "allow_dir", []), *_from_environment(ENV_BOTH)]
    inputs = [*getattr(args, "input_dir", []), *_from_environment(ENV_INPUT), *both]
    outputs = [] if getattr(args, "read_only", False) else [
        *getattr(args, "output_dir", []), *_from_environment(ENV_OUTPUT), *both]
    return Access.from_folders(inputs, outputs)


def _arguments(text: str) -> dict:
    try:
        raw = Path(text[1:]).read_text(encoding="utf-8") if text.startswith("@") else text
        value = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ToolError("invalid_input", f"--args n'est pas un JSON lisible : {exc}") from exc
    if not isinstance(value, dict):
        raise ToolError("invalid_input", "--args doit être un objet JSON.")
    return value


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="mantalayers-mcp %(levelname)s %(message)s")
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        access = access_from(args)
    except ToolError as error:
        print(f"mantalayers-mcp : {error.message}", file=sys.stderr)
        return 2
    command = args.command or "serve"
    if command == "tools":
        rows = [{"name": tool.name, "permission": tool.permission, "description": tool.description,
                 **({"input_schema": tool.input_schema()} if args.schema else {})} for tool in TOOLS]
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if command == "call":
        try:
            result = dispatch(access, args.tool, _arguments(args.args))
        except ToolError as error:
            print(json.dumps({"error": error.to_dict()}, ensure_ascii=False, indent=2))
            return EXIT_CODES.get(error.code, 1)
        data = dict(result.data)
        if result.images:
            data["images"] = [{"mime": mime, "bytes": len(content)} for mime, content in result.images]
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0
    if not access.inputs and not access.outputs:
        logging.getLogger("mantalayers.mcp").warning("No allowed folder: every project call will be refused.")
    from .server import serve
    asyncio.run(serve(access))
    return 0
