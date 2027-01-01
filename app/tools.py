"""The tool registry and the first tools."""
import ast
import asyncio
import ipaddress
import operator
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Awaitable, Callable, get_type_hints
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app import config, db


class ToolError(Exception):
    """A failure the model should read and react to."""


class Args(BaseModel):
    """Base for tool arguments. Rejects any argument we did not define."""
    model_config = ConfigDict(extra="forbid")


@dataclass
class Tool:
    name: str
    description: str
    schema: dict                              # JSON Schema the model sees
    run: Callable[..., Awaitable[str]]
    risk: str = "write"                       # read | memory | network | local | write | control
    untrusted: bool = False                   # output may contain text written by strangers
    timeout: float = 60
    args_model: type[BaseModel] | None = None

    def check(self, args: dict):
        return self.args_model.model_validate(args) if self.args_model else args


TOOLS: dict[str, Tool] = {}
context_providers: list[Callable[[str], Awaitable[str]]] = []  # add text to the system prompt


def tool(risk: str, untrusted: bool = False, timeout: float = 60):
    """Register an async function with one Pydantic argument as a tool."""
    def wrap(fn):
        model = get_type_hints(fn)["args"]
        TOOLS[fn.__name__] = Tool(fn.__name__, (fn.__doc__ or "").strip(), model.model_json_schema(),
                                  fn, risk, untrusted, timeout, model)
        return fn
    return wrap


def specs() -> list[dict]:
    return [{"name": t.name, "description": t.description, "schema": t.schema}
            for t in sorted(TOOLS.values(), key=lambda t: t.name)]


# ---------- calculate ----------

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.truediv, ast.Mod: operator.mod, ast.USub: operator.neg}


def evaluate(node) -> float:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        return OPS[type(node.op)](evaluate(node.left), evaluate(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in OPS:
        return OPS[type(node.op)](evaluate(node.operand))
    raise ToolError("Only numbers and + - * / % ( ) are allowed.")


class CalculateArgs(Args):
    expression: str = Field(max_length=200, description="For example (1299 * 0.82) / 12")


@tool(risk="read")
async def calculate(args: CalculateArgs) -> str:
    """Do exact arithmetic. Use this for any sum; do not calculate in your head."""
    try:
        return str(evaluate(ast.parse(args.expression, mode="eval").body))
    except (SyntaxError, ZeroDivisionError, OverflowError) as e:
        raise ToolError(f"Cannot calculate that: {e}") from None


# ---------- save_note ----------

NOTES = config.DATA / "notes"


class SaveNoteArgs(Args):
    title: str = Field(min_length=1, max_length=80)
    text: str = Field(max_length=20_000)


@tool(risk="local")
async def save_note(args: SaveNoteArgs) -> str:
    """Save a note as a Markdown file on the user's laptop."""
    slug = re.sub(r"[^a-z0-9]+", "-", args.title.lower()).strip("-") or "note"
    NOTES.mkdir(exist_ok=True)
    path = NOTES / f"{slug}.md"
    try:
        with path.open("x", encoding="utf-8") as f:  # "x" refuses to overwrite
            f.write(f"# {args.title}\n\n{args.text}\n")
    except FileExistsError:
        raise ToolError("A note with that title exists. Choose another title.") from None
    return f"Saved {path.name}"


# ---------- fetch_page ----------

MAX_PAGE_BYTES = 2_000_000


async def check_public(url: str) -> tuple[str, str]:
    """Allow only https addresses on the public internet. Returns (host, checked IP)."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.port not in (None, 443):
        raise ToolError("Only plain https:// addresses are allowed.")
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            parts.hostname, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ToolError("That site does not exist.") from None
    addresses = [ipaddress.ip_address(item[4][0]) for item in found]
    if not addresses or not all(a.is_global for a in addresses):
        raise ToolError("That address is on a private network.")
    ip = addresses[0]
    return parts.hostname.lower(), f"[{ip}]" if ip.version == 6 else str(ip)


def pinned(url: str, host: str, ip: str) -> dict:
    """Connect to the IP we checked, while TLS still verifies the real host name.
    Without this, DNS could answer differently the second time (DNS rebinding)."""
    parts = urlsplit(url)
    return {"url": urlunsplit(("https", ip, parts.path or "/", parts.query, "")),
            "headers": {"Host": host, "User-Agent": "personal-assistant"},
            "extensions": {"sni_hostname": host}}


class PageText(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer"}

    def __init__(self):
        super().__init__()
        self.depth, self.parts = 0, []

    def handle_starttag(self, tag, attrs):
        self.depth += tag in self.SKIP

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if not self.depth and data.strip():
            self.parts.append(" ".join(data.split()))


class FetchPageArgs(Args):
    url: str = Field(max_length=2000, description="A full https:// address")


@tool(risk="network", untrusted=True)
async def fetch_page(args: FetchPageArgs) -> str:
    """Read the text of one web page. The user approves each new website."""
    try:
        return await read_page(args.url)
    except httpx.HTTPError as e:
        raise ToolError(f"The page could not be read: {type(e).__name__}") from None


async def read_page(url: str) -> str:
    host, ip = await check_public(url)
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as http:
        for _ in range(4):
            async with http.stream("GET", **pinned(url, host, ip)) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers["location"])
                    new_host, ip = await check_public(url)
                    if new_host != host:
                        return f"The page moved to another site: {url}. Fetch that address if needed."
                    continue
                body = b""
                async for part in r.aiter_bytes():
                    body += part
                    if len(body) > MAX_PAGE_BYTES:
                        break
                text = body.decode(r.encoding or "utf-8", errors="replace")
                if "html" in r.headers.get("content-type", ""):
                    parser = PageText()
                    parser.feed(text)
                    text = "\n".join(parser.parts)
                return f"Status {r.status_code}\n{text[:12_000]}"
    raise ToolError("Too many redirects.")


db.setup("CREATE TABLE IF NOT EXISTS allowed_sites (host TEXT PRIMARY KEY, added TEXT NOT NULL);")
