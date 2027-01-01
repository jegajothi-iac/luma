"""One interface, three providers. Everything else in the app calls stream() and embed().

stream() yields pieces of text as they arrive, then one Reply at the end.
Messages use our own neutral shape:
  {"role": "user", "text": str, "images": [data-URL, ...]}
  {"role": "assistant", "text": str, "reply": Reply}   (reply only inside a running turn)
  {"role": "tool", "results": [{"id", "name", "text", "error"}]}
"""
import json
import uuid
from dataclasses import dataclass, field

import anthropic
import httpx

from app import config


class LLMError(Exception):
    """A model problem we can explain to the user."""


@dataclass
class Call:
    id: str
    name: str
    args: dict


@dataclass
class Reply:
    text: str
    calls: list[Call] = field(default_factory=list)
    raw: object = None  # the provider's own version of this message
    tokens_in: int = 0
    tokens_out: int = 0


def split_image(data_url: str) -> tuple[str, str]:
    """'data:image/png;base64,AAAA' -> ('image/png', 'AAAA')"""
    head, _, data = data_url.partition(",")
    media_type = head.removeprefix("data:").removesuffix(";base64")
    if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"} or not data:
        raise LLMError("Only PNG, JPEG, WebP and GIF images are supported.")
    return media_type, data


# ---------- Ollama: a model running on this laptop ----------

def to_ollama(system: tuple[str, str], messages: list[dict]) -> list[dict]:
    out = [{"role": "system", "content": "\n\n".join(part for part in system if part)}]
    for m in messages:
        if m["role"] == "user":
            item = {"role": "user", "content": m["text"]}
            if m.get("images"):
                item["images"] = [split_image(i)[1] for i in m["images"]]
            out.append(item)
        elif m["role"] == "assistant":
            item = {"role": "assistant", "content": m["text"]}
            if m.get("reply") and m["reply"].calls:
                item["tool_calls"] = [
                    {"type": "function", "function": {"name": c.name, "arguments": c.args}}
                    for c in m["reply"].calls
                ]
            out.append(item)
        else:
            for r in m["results"]:
                out.append({"role": "tool", "tool_name": r["name"], "content": r["text"]})
    return out


async def ollama_stream(system, messages, tools):
    body = {
        "model": config.OLLAMA_MODEL,
        "messages": to_ollama(system, messages),
        "stream": True,
        "think": config.OLLAMA_THINK,
        "options": {"num_ctx": config.OLLAMA_CTX},
    }
    if tools:
        body["tools"] = [
            {"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["schema"]}}
            for t in tools
        ]
    reply = Reply(text="")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=600)) as http:
            async with http.stream("POST", f"{config.OLLAMA_URL}/api/chat", json=body) as r:
                if r.status_code != 200:
                    detail = (await r.aread()).decode(errors="replace")[:300]
                    raise LLMError(f"Ollama answered {r.status_code}: {detail}")
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise LLMError(f"Ollama: {chunk['error']}")
                    message = chunk.get("message", {})
                    if message.get("content"):
                        reply.text += message["content"]
                        yield message["content"]
                    for c in message.get("tool_calls") or []:
                        fn = c["function"]
                        reply.calls.append(Call(uuid.uuid4().hex, fn["name"], fn.get("arguments") or {}))
                    if chunk.get("done"):
                        reply.tokens_in = chunk.get("prompt_eval_count", 0)
                        reply.tokens_out = chunk.get("eval_count", 0)
    except httpx.ConnectError:
        raise LLMError("Cannot reach Ollama. Is it running?") from None
    except httpx.TimeoutException:
        raise LLMError("The local model took too long. Try a smaller model.") from None
    yield reply


# ---------- Claude: a model behind an API ----------

def to_claude(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        if m["role"] == "user":
            content = []
            for image in m.get("images") or []:
                media_type, data = split_image(image)
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": media_type, "data": data}})
            content.append({"type": "text", "text": m["text"]})
            out.append({"role": "user", "content": content})
        elif m["role"] == "assistant":
            # Inside a turn, send the original blocks back unchanged (thinking included).
            out.append({"role": "assistant",
                        "content": m["reply"].raw if m.get("reply") else m["text"]})
        else:
            out.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": r["id"],
                 "content": r["text"], "is_error": r["error"]}
                for r in m["results"]
            ]})
    return out


async def claude_stream(system, messages, tools):
    stable, changing = system
    blocks = [{"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}}]
    if changing:
        blocks.append({"type": "text", "text": changing})
    request = {
        "model": config.CLAUDE_MODEL,
        "max_tokens": 16000,
        "system": blocks,
        "messages": to_claude(messages),
        "output_config": {"effort": "medium"},
    }
    if tools:
        request["tools"] = [
            {"name": t["name"], "description": t["description"], "input_schema": t["schema"]}
            for t in tools
        ]
    if not config.CLAUDE_MODEL.startswith("claude-haiku"):
        # If a safety filter declines by mistake, let another Claude model answer.
        request["betas"] = ["server-side-fallback-2026-07-01"]
        request["fallbacks"] = "default"
    try:
        async with anthropic.AsyncAnthropic() as client:
            async with client.beta.messages.stream(**request) as events:
                async for event in events:
                    if event.type == "text":
                        yield event.text
                final = await events.get_final_message()
    except anthropic.AuthenticationError:
        raise LLMError("The Claude API key was rejected. Check ANTHROPIC_API_KEY.") from None
    except anthropic.RateLimitError:
        raise LLMError("Claude rate limit reached. Wait a minute and try again.") from None
    except anthropic.APIStatusError as e:
        raise LLMError(f"Claude answered: {e.message}") from None
    except anthropic.APIConnectionError:
        raise LLMError("Cannot reach the Claude API. Check your connection.") from None

    if final.stop_reason == "refusal":
        raise LLMError("The model declined this request.")
    reply = Reply(
        text="".join(b.text for b in final.content if b.type == "text"),
        raw=final.content,
        tokens_in=final.usage.input_tokens,
        tokens_out=final.usage.output_tokens,
    )
    if final.stop_reason == "tool_use":  # never run calls from a cut-off answer
        reply.calls = [Call(b.id, b.name, b.input) for b in final.content if b.type == "tool_use"]
    yield reply


# ---------- Gemini: a free cloud model, only for chats without private data ----------

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions?alt=sse"


def to_gemini(messages: list[dict]) -> list[dict]:
    steps = []
    for m in messages:
        if m["role"] == "user":
            content = []
            for image in m.get("images") or []:
                media_type, data = split_image(image)
                content.append({"type": "image", "mime_type": media_type, "data": data})
            content.append({"type": "text", "text": m["text"]})
            steps.append({"type": "user_input", "content": content})
        elif m["role"] == "assistant":
            # Inside a turn, send the original steps back unchanged (signed thoughts included).
            steps += m["reply"].raw if m.get("reply") else [
                {"type": "model_output", "content": [{"type": "text", "text": m["text"]}]}]
        else:
            steps += [{"type": "function_result", "call_id": r["id"], "name": r["name"], "is_error": r["error"],
                       "result": [{"type": "text", "text": r["text"]}]} for r in m["results"]]
    return steps


def simple_schema(schema: dict) -> dict:
    """Only the parts that Google documents. Our own code still checks every argument in full."""
    keep = ("type", "description", "enum", "items")
    return {"type": "object", "required": schema.get("required", []), "properties": {
        name: {k: v for k, v in field.items() if k in keep} for name, field in schema["properties"].items()}}


def gemini_error(status: int, body: bytes) -> LLMError:
    try:
        message = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = body.decode(errors="replace")
    if status in (401, 403) or "API key" in message:
        return LLMError("Gemini rejected the key. Check GEMINI_API_KEY. A new key can take a minute to work.")
    if status == 429:
        return LLMError("The free Gemini limit is reached. Try again later, or start a chat with the local model.")
    return LLMError(f"Gemini answered {status}: {message[:300]}")


async def gemini_stream(system, messages, tools):
    request = {
        "model": config.GEMINI_MODEL,
        "system_instruction": "\n\n".join(part for part in system if part),
        "input": to_gemini(messages),
        "stream": True,
        "store": False,  # we send the whole chat each time, so Google need not keep it for us
    }
    if tools:
        request["tools"] = [
            {"type": "function", "name": t["name"], "description": t["description"],
             "parameters": simple_schema(t["schema"])}
            for t in tools
        ]
    reply, steps, pieces, status = Reply(text=""), {}, {}, ""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=300)) as http:
            async with http.stream("POST", GEMINI_URL, json=request,
                                   headers={"x-goog-api-key": config.GEMINI_API_KEY}) as r:
                if r.status_code != 200:
                    raise gemini_error(r.status_code, await r.aread())
                async for line in r.aiter_lines():
                    if not line.startswith("data: {"):
                        continue  # event names, empty lines and the final [DONE]
                    event = json.loads(line[6:])
                    kind, index, delta = event.get("event_type"), event.get("index"), event.get("delta") or {}
                    if kind == "error":
                        raise LLMError(f"Gemini: {event['error'].get('message', 'unknown error')}")
                    if kind == "step.start":
                        steps[index], pieces[index] = event["step"], ""
                    elif delta.get("type") == "text":
                        pieces[index] += delta["text"]
                        reply.text += delta["text"]
                        yield delta["text"]
                    elif delta.get("type") == "arguments_delta":
                        pieces[index] += delta["arguments"]
                    elif delta.get("type") == "thought_signature":
                        steps[index]["signature"] = delta["signature"]
                    interaction = event.get("interaction") or event
                    status = interaction.get("status") or status
                    if usage := interaction.get("usage"):
                        reply.tokens_in = usage.get("total_input_tokens", 0)
                        reply.tokens_out = usage.get("total_output_tokens", 0) + usage.get("total_thought_tokens", 0)
        for index, step in steps.items():
            if step["type"] == "model_output":
                step["content"] = [{"type": "text", "text": pieces[index]}]
            elif step["type"] == "function_call" and pieces[index]:
                step["arguments"] = json.loads(pieces[index])
    except httpx.HTTPError:
        raise LLMError("The connection to Gemini failed. Try again, or use the local model.") from None
    except ValueError:
        raise LLMError("Gemini sent something unreadable. Try again.") from None

    reply.raw = [s for s in steps.values() if s["type"] != "model_output" or s["content"][0]["text"]]
    if status in ("completed", "requires_action"):  # never run calls from a cut-off answer
        reply.calls = [Call(s["id"], s["name"], s["arguments"]) for s in reply.raw if s["type"] == "function_call"]
    elif status != "incomplete":
        raise LLMError("Gemini stopped before the end. Try again, or use the local model.")
    if not reply.text and not reply.calls:
        raise LLMError("Gemini gave no answer. It may have declined the request.")
    yield reply


# ---------- What the rest of the app uses ----------

async def stream(system: tuple[str, str], messages: list[dict], tools: list[dict], provider: str = ""):
    """provider is "ollama", "claude", "gemini" or "" for the default in .env."""
    provider = provider or config.PROVIDER
    if provider == "claude" and not config.CLOUD:
        raise LLMError("The cloud model is switched off. Set CLOUD=on in .env to use it.")
    if provider == "gemini" and not config.GEMINI_API_KEY:
        raise LLMError("Gemini is switched off. Add GEMINI_API_KEY to .env to use it.")
    streams = {"ollama": ollama_stream, "claude": claude_stream, "gemini": gemini_stream}
    async for event in streams[provider](system, messages, tools):
        yield event


async def embed(texts: list[str]) -> list[list[float]]:
    """Turn texts into vectors. Always local, so your documents stay on the laptop."""
    try:
        async with httpx.AsyncClient(timeout=120) as http:
            r = await http.post(f"{config.OLLAMA_URL}/api/embed",
                                json={"model": config.EMBED_MODEL, "input": texts})
    except httpx.HTTPError:
        raise LLMError("Cannot reach Ollama for embeddings.") from None
    if r.status_code != 200:
        raise LLMError(f"Embedding failed: {r.text[:200]}")
    return r.json()["embeddings"]
