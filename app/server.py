"""The web server: sign-in, chat streaming, and loading of features."""
import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import secrets
import time
from contextlib import asynccontextmanager
from importlib import import_module
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import config, db
from app.agent import run_turn
from app.llm import LLMError

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its lines would log full web addresses
log = logging.getLogger("assistant")
mimetypes.add_type("text/javascript", ".js")  # some Windows machines get this wrong

if len(config.APP_TOKEN) < 32:
    raise SystemExit("Set APP_TOKEN in .env to a random value of at least 32 characters.")
SESSION_DAYS = 7
db.setup("CREATE TABLE IF NOT EXISTS sessions (id_hash TEXT PRIMARY KEY, expires REAL NOT NULL);")


def hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def signed_in(request: Request) -> bool:
    cookie = request.cookies.get("session", "")
    return bool(cookie and db.rows("SELECT 1 FROM sessions WHERE id_hash = ? AND expires > ?",
                                   hashed(cookie), time.time()))


# Each later phase is one module in app/, switched on by name in FEATURES.
features = [import_module(f"app.{name}") for name in config.FEATURES]


@asynccontextmanager
async def lifespan(app):
    for feature in features:
        if hasattr(feature, "start"):
            await feature.start()
    yield
    for feature in reversed(features):
        if hasattr(feature, "stop"):
            await feature.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    # Sign-in needs no session. Neither do the webhooks of Phase 8, which check a key of their own.
    open_to_all = path == "/api/login" or path.startswith("/api/hooks/")
    if path.startswith("/api/") and not open_to_all and not signed_in(request):
        return JSONResponse({"detail": "Sign in first."}, status_code=401)
    response = await call_next(request)
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


class Login(BaseModel):
    token: str = Field(max_length=200)


@app.post("/api/login")
async def login(body: Login, request: Request):
    if not hmac.compare_digest(body.token.encode(), config.APP_TOKEN.encode()):
        await asyncio.sleep(1)
        raise HTTPException(401, "That token is not right.")
    session = secrets.token_urlsafe(32)
    db.run("DELETE FROM sessions WHERE expires < ?", time.time())
    db.run("INSERT INTO sessions (id_hash, expires) VALUES (?, ?)",
           hashed(session), time.time() + SESSION_DAYS * 86400)
    response = JSONResponse({"ok": True})
    response.set_cookie("session", session, max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")
    return response


@app.post("/api/logout")
async def logout(request: Request):
    db.run("DELETE FROM sessions WHERE id_hash = ?", hashed(request.cookies.get("session", "")))
    response = JSONResponse({"ok": True})
    response.delete_cookie("session")
    return response


class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    conversation_id: str | None = None
    images: list[str] = Field(default_factory=list, max_length=4)
    provider: Literal["", "ollama", "claude", "gemini"] = ""


running: dict[str, asyncio.Task] = {}


@app.post("/api/chat")
async def chat(body: ChatIn):
    if any(len(image) > 7_000_000 for image in body.images):
        raise HTTPException(413, "Images must be smaller than 5 MB.")
    conv_id, public = body.conversation_id, body.provider == "gemini"
    if conv_id is None:
        conv_id = db.new_conversation(body.text[:60], public)
    elif not (found := db.rows("SELECT public FROM conversations WHERE id = ?", conv_id)):
        raise HTTPException(404, "No such conversation.")
    elif found[0]["public"] != public:
        raise HTTPException(409, "Gemini chats stay separate, so that nothing private gets there. Start a new chat.")
    if conv_id in running:
        raise HTTPException(409, "Still working on the last message.")

    events: asyncio.Queue = asyncio.Queue()

    async def work():
        try:
            await run_turn(conv_id, body.text, events.put_nowait, body.images, provider=body.provider)
        except LLMError as e:
            events.put_nowait({"type": "error", "text": str(e)})
        except Exception:
            log.exception("turn failed")
            events.put_nowait({"type": "error", "text": "Something broke. See the server log."})
        finally:
            running.pop(conv_id, None)
            events.put_nowait(None)

    # The work is its own task, so it finishes even if you close the browser tab.
    running[conv_id] = asyncio.create_task(work())

    async def lines():
        yield json.dumps({"type": "start", "conversation_id": conv_id}) + "\n"
        while (event := await events.get()) is not None:
            yield json.dumps(event) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson")


@app.post("/api/conversations/{conv_id}/stop")
async def stop(conv_id: str):
    if task := running.get(conv_id):
        task.cancel()
    return {"ok": True}


@app.get("/api/conversations")
async def conversations():
    return db.rows("SELECT id, title, unread, public FROM conversations ORDER BY unread DESC, created DESC LIMIT 100")


@app.get("/api/conversations/{conv_id}")
async def conversation(conv_id: str):
    db.run("UPDATE conversations SET unread = 0 WHERE id = ?", conv_id)
    return db.rows("SELECT role, text FROM messages WHERE conv_id = ? ORDER BY id", conv_id)


@app.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    db.run("DELETE FROM conversations WHERE id = ?", conv_id)
    return {"ok": True}


@app.get("/api/features")
async def list_features():
    models = [{"id": "ollama", "label": f"Local: {config.OLLAMA_MODEL}"}]
    if config.CLOUD:
        models.append({"id": "claude", "label": f"Cloud: {config.CLAUDE_MODEL}"})
    if config.GEMINI_API_KEY:
        models.append({"id": "gemini", "label": f"Free cloud, not private: {config.GEMINI_MODEL}"})
    return {"features": config.FEATURES, "models": models, "default": config.PROVIDER}


for feature in features:
    if hasattr(feature, "router"):
        app.include_router(feature.router)

app.mount("/", StaticFiles(directory=config.ROOT / "web", html=True))
