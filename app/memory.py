"""Long-term memory: short facts the assistant keeps, and you can see and delete."""
import math

from fastapi import APIRouter
from pydantic import Field

from app import db
from app.llm import LLMError, embed
from app.rag import pack, unpack
from app.tools import Args, ToolError, context_providers, tool

router = APIRouter()
SAME = 0.92      # above this, two facts say the same thing
RELATED = 0.35   # low on purpose: one fact too many is better than a missed allergy

db.setup("""
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY, fact TEXT NOT NULL, vector BLOB NOT NULL, created TEXT NOT NULL
);
""")


async def ranked(text: str) -> list[tuple[float, dict]]:
    [vector] = await embed([f"task: sentence similarity | query: {text}"])
    scored = [(math.sumprod(vector, unpack(m["vector"])), m) for m in db.rows("SELECT * FROM memories")]
    return sorted(scored, key=lambda pair: pair[0], reverse=True)


class RememberArgs(Args):
    fact: str = Field(min_length=5, max_length=300,
                      description="One full sentence, for example: The user is allergic to peanuts.")


@tool(risk="memory")
async def remember(args: RememberArgs) -> str:
    """Keep one lasting fact about the user: a preference, person, plan or goal.
    Always use it when the user asks you to remember something.
    Do not keep passwords, card numbers, or things that only matter today."""
    [vector] = await embed([f"task: sentence similarity | query: {args.fact}"])
    near = await ranked(args.fact)
    if near and near[0][0] > SAME:
        db.run("UPDATE memories SET fact = ?, vector = ?, created = ? WHERE id = ?",
               args.fact, pack(vector), db.now(), near[0][1]["id"])
        return "Updated an earlier memory."
    db.run("INSERT INTO memories (fact, vector, created) VALUES (?, ?, ?)",
           args.fact, pack(vector), db.now())
    return "Remembered."


class ForgetArgs(Args):
    memory_id: int = Field(description="The number shown in brackets before the memory")


@tool(risk="memory")
async def forget(args: ForgetArgs) -> str:
    """Delete one memory, when the user asks you to forget it or says it is wrong."""
    if not db.rows("SELECT 1 FROM memories WHERE id = ?", args.memory_id):
        raise ToolError("There is no memory with that number.")
    db.run("DELETE FROM memories WHERE id = ?", args.memory_id)
    return "Forgotten."


async def recall(text: str) -> str:
    """Runs before every turn and adds the most relevant facts to the prompt."""
    try:
        near = [m for score, m in await ranked(text[:1000]) if score > RELATED][:8]
    except LLMError:
        return ""  # memory is a bonus; never block a chat because of it
    if not near:
        return ""
    return "What you know about me:\n" + "\n".join(
        f"[{m['id']}] {m['fact']} (noted {m['created'][:10]})" for m in near)


context_providers.append(recall)


@router.get("/api/memories")
async def list_memories():
    return db.rows("SELECT id, fact AS title, substr(created, 1, 10) AS detail FROM memories ORDER BY id DESC")


@router.delete("/api/memories/{memory_id}")
async def remove_memory(memory_id: int):
    db.run("DELETE FROM memories WHERE id = ?", memory_id)
    return {"ok": True}
