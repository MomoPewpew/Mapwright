#!/usr/bin/env python3
"""Drive the Mapwright MCP server over stdio, like an MCP client would.

usage: mcp_call.py OUTDIR '[["tool", {args}], ...]'
Prints each result's text; saves image blocks to OUTDIR/<n>.jpg.
"""
import asyncio
import base64
import json
import sys
import time
import urllib.request
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

HERE = Path(__file__).resolve().parent.parent


def wait_connected(timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:47800/status", timeout=2) as r:
                if json.load(r).get("connected"):
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


async def main(outdir: Path, calls: list):
    params = StdioServerParameters(command=str(HERE / ".venv/bin/python"), args=[str(HERE / "mapwright_server.py")])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print(f"# {len(tools.tools)} tools: {', '.join(t.name for t in tools.tools)}")
            print("# codex connected:", await asyncio.to_thread(wait_connected))
            for i, (name, args) in enumerate(calls):
                res = await session.call_tool(name, args, read_timeout_seconds=90)
                print(f"\n## {i} {name} {'ERROR' if res.is_error else 'ok'}")
                for block in res.content:
                    if block.type == "text":
                        print(block.text[:4000])
                    elif block.type == "image":
                        p = outdir / f"{i}_{name}.jpg"
                        p.write_bytes(base64.b64decode(block.data))
                        print(f"[image saved: {p}]")


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    asyncio.run(main(out, json.loads(sys.argv[2])))
