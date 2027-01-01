"""Phase 1: the smallest possible conversation with a model. Run it with claude or gemini to try those."""
import asyncio
import sys

from app import llm


async def main():
    system = ("You are a helpful assistant. Answer in two sentences.", "")
    messages = [{"role": "user", "text": "What is a token in a language model?"}]
    provider = sys.argv[1] if len(sys.argv) > 1 else ""
    async for event in llm.stream(system, messages, [], provider):
        if isinstance(event, str):
            print(event, end="", flush=True)
        else:
            print(f"\n\n[{event.tokens_in} tokens in, {event.tokens_out} tokens out]")


asyncio.run(main())
