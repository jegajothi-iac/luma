"""Phase 2 version: one model call, no tools yet."""
from app import config, db, llm

SYSTEM = f"You are {config.NAME}, my personal assistant. Be brief. Say so when you are not sure."


async def run_turn(conv_id, text, emit, images=None, source="chat", provider="") -> str:
    messages = db.history(conv_id) + [{"role": "user", "text": text, "images": images or []}]
    db.add_message(conv_id, "user", text)
    reply = None
    async for event in llm.stream((SYSTEM, ""), messages, [], provider):
        if isinstance(event, str):
            emit({"type": "text", "text": event})
        else:
            reply = event
    db.add_message(conv_id, "assistant", reply.text)
    return reply.text
