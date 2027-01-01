"""Connect MCP servers and offer their tools to the assistant.

mcp.json says which servers to start and which of their tools we accept, with a risk for each.
The server does not get to choose its own risk level."""
import asyncio
import hashlib
import json
import logging
import os
import sys

from mcp import Client, StdioServerParameters
from mcp.types import TextContent

from app import config, db
from app.tools import TOOLS, Tool, ToolError

log = logging.getLogger("assistant")
SERVERS = config.ROOT / "mcp.json"
stopping = asyncio.Event()
tasks: list[asyncio.Task] = []

db.setup("CREATE TABLE IF NOT EXISTS mcp_pins (tool TEXT PRIMARY KEY, sha TEXT NOT NULL);")


def unchanged(name: str, definition: dict) -> bool:
    """Remember each tool's description on first use. Refuse it if it later changes."""
    sha = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
    known = db.rows("SELECT sha FROM mcp_pins WHERE tool = ?", name)
    if not known:
        db.run("INSERT INTO mcp_pins (tool, sha) VALUES (?, ?)", name, sha)
    return not known or known[0]["sha"] == sha


def make_tool(client, server: str, remote, risk: str) -> Tool:
    async def run(args: dict) -> str:
        result = await client.call_tool(remote.name, args)
        text = "\n".join(b.text for b in result.content if isinstance(b, TextContent))
        if result.is_error:
            raise ToolError(text or "The connector reported an error.")
        return text or "(no text returned)"

    return Tool(f"{server}_{remote.name}", remote.description or "", remote.input_schema,
                run, risk=risk, untrusted=True)


async def keep_connected(name: str, settings: dict, ready: asyncio.Event):
    # Secrets named in "env" come from .env. The model never sees them.
    secrets = {key: os.environ.get(key, "") for key in settings.get("env", [])}
    server = StdioServerParameters(command=settings["command"], args=settings["args"],
                                   env={"PYTHONPATH": str(config.ROOT), **secrets})
    try:
        async with Client(server) as client:
            for remote in (await client.list_tools()).tools:
                risk = settings["tools"].get(remote.name)
                definition = {"description": remote.description, "schema": remote.input_schema}
                if risk is None:
                    log.info("connector %s: ignoring tool %s", name, remote.name)
                elif not unchanged(f"{name}_{remote.name}", definition):
                    log.warning("connector %s: %s changed. Review it, then run:"
                                " uv run python -m app.mcp_bridge accept", name, remote.name)
                else:
                    TOOLS[f"{name}_{remote.name}"] = make_tool(client, name, remote, risk)
            log.info("connector %s is ready", name)
            ready.set()
            await stopping.wait()
    except Exception:
        log.exception("connector %s stopped", name)
    finally:
        for tool_name in [t for t in TOOLS if t.startswith(f"{name}_")]:
            del TOOLS[tool_name]
        ready.set()


async def start():
    for name, settings in json.loads(SERVERS.read_text())["servers"].items():
        ready = asyncio.Event()
        tasks.append(asyncio.create_task(keep_connected(name, settings, ready)))
        try:
            await asyncio.wait_for(ready.wait(), 30)
        except TimeoutError:
            log.warning("connector %s is slow to start", name)


async def stop():
    stopping.set()
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__" and sys.argv[1:] == ["accept"]:
    db.run("DELETE FROM mcp_pins")
    print("Pins cleared. The next start will accept the current tool descriptions.")
