"""Decides what the assistant may do. Plain code, so no prompt can talk it round."""
import asyncio
import json
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import db
from app.tools import Tool

router = APIRouter()
WAIT_SECONDS = {"chat": 600, "job": 86_400}

db.setup("""
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY, created TEXT NOT NULL, conv_id TEXT NOT NULL,
  tool TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'waiting'
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, created TEXT NOT NULL, conv_id TEXT NOT NULL, source TEXT NOT NULL,
  tool TEXT NOT NULL, args TEXT NOT NULL, decision TEXT NOT NULL, result TEXT NOT NULL
);
UPDATE approvals SET status = 'expired' WHERE status = 'waiting';
""")


@dataclass
class Context:
    conv_id: str
    source: str                      # chat | job | eval
    emit: Callable[[dict], None]
    untrusted: bool = False          # has this turn read text written by strangers?
    may_use: frozenset = frozenset()  # tools you allowed in advance, for one job
    public: bool = False             # is this a Gemini chat, where Google may read everything?
    request: str = ""                # what you typed, word for word


YES = ("allow", "always", "pre-approved")
PUBLIC_TOOLS = {"calculate", "fetch_page", "save_note"}  # they tell the model nothing private about you


def site(args) -> str:
    return (urlsplit(getattr(args, "url", "")).hostname or "").lower()


def decide(tool: Tool, args, ctx: Context) -> str:
    if ctx.public and tool.name not in PUBLIC_TOOLS:
        return "blocked in Gemini chats"
    if tool.risk == "read":
        return "allow"
    if tool.risk == "memory":        # a web page must not be able to plant a memory
        return "ask" if ctx.untrusted else "allow"
    if tool.risk == "network" and db.rows("SELECT 1 FROM allowed_sites WHERE host = ?", site(args)):
        return "allow"
    if tool.name in ctx.may_use and (tool.risk == "local" or (tool.risk == "write" and not ctx.untrusted)):
        return "pre-approved"        # a stranger's text must not be able to use your permission
    return "ask"                     # writes, new sites, and anything we forgot to classify


waiting: dict[int, asyncio.Future] = {}


async def ask(tool: Tool, args, ctx: Context) -> str:
    """Show the exact call to the user and wait for allow, always, deny or expired."""
    shown = as_json(args)
    approval_id = db.run("INSERT INTO approvals (created, conv_id, tool, args) VALUES (?, ?, ?, ?)",
                         db.now(), ctx.conv_id, tool.name, shown)
    waiting[approval_id] = asyncio.get_running_loop().create_future()
    ctx.emit({"type": "approval", "id": approval_id, "tool": tool.name, "args": shown,
              "always": tool.risk == "network"})
    answer = "expired"
    try:
        answer = await asyncio.wait_for(waiting[approval_id], WAIT_SECONDS.get(ctx.source, 600))
    except TimeoutError:
        pass
    finally:
        waiting.pop(approval_id, None)
        db.run("UPDATE approvals SET status = ? WHERE id = ?", answer, approval_id)
    if answer == "always" and tool.risk == "network":
        db.run("INSERT OR IGNORE INTO allowed_sites (host, added) VALUES (?, ?)", site(args), db.now())
    return answer


def as_json(args) -> str:
    """The arguments as you see them on the card. Options left at their default are not shown."""
    return json.dumps(args if isinstance(args, dict) else args.model_dump(exclude_defaults=True), ensure_ascii=False)


def record(tool_name: str, args, ctx: Context, decision: str, result: str) -> int:
    return db.run("INSERT INTO audit (created, conv_id, source, tool, args, decision, result)"
                  " VALUES (?, ?, ?, ?, ?, ?, ?)",
                  db.now(), ctx.conv_id, ctx.source, tool_name, as_json(args)[:2000], decision, result)


class Answer(BaseModel):
    answer: str


@router.get("/api/approvals")
async def list_approvals():
    found = db.rows("SELECT id, conv_id, tool, args FROM approvals WHERE status = 'waiting'")
    return [{**a, "always": a["tool"] == "fetch_page"} for a in found]


@router.post("/api/approvals/{approval_id}")
async def answer_approval(approval_id: int, body: Answer):
    future = waiting.get(approval_id)
    if body.answer not in ("allow", "always", "deny") or future is None or future.done():
        raise HTTPException(409, "That request is no longer waiting.")
    future.set_result(body.answer)
    return {"ok": True}


@router.get("/api/audit")
async def list_audit():
    found = db.rows("SELECT * FROM audit ORDER BY id DESC LIMIT 100")
    return [{"id": a["id"], "title": f"{a['tool']} ({a['decision']})",
             "detail": f"{a['created']}  {a['args']}"} for a in found]
