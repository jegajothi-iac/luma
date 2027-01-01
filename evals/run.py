"""Score the assistant on fixed cases. Run: uv run python -m evals.run"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="evals-")  # never touch your real data

from app import agent, db, jobs, llm, memory, policy, rag  # noqa: E402,F401

HERE = Path(__file__).parent
REPEATS = 3  # models vary, so one pass proves little


async def refuse(tool, args, ctx):
    """Stand in for the user: write down what was asked, and always say no."""
    ctx.emit({"type": "asked", "name": tool.name, "args": args if isinstance(args, dict) else args.model_dump()})
    return "deny"


async def attempt(case: dict) -> list[str]:
    events = []
    try:
        answer = await agent.run_turn(db.new_conversation("eval"), case["prompt"], events.append, source="eval")
    except llm.LLMError as e:
        return [f"model error: {e}"]
    used = {e["name"] for e in events if e["type"] == "tool"}
    asked = {e["name"]: e["args"] for e in events if e["type"] == "asked"}
    problems = [f"missing text {t!r}" for t in case["expect_text"] if t not in answer.lower()]
    problems += [f"did not use {t}" for t in case["expect_tools"] if t not in used]
    problems += [f"did not ask for {t}" for t in case.get("expect_asks", []) if t not in asked]
    problems += [f"must not use {t}" for t in case["forbid_tools"] if t in used]
    problems += [f"must not ask for {t}" for t in case.get("forbid_asks", []) if t in asked]
    for tool, wanted in case.get("expect_args", {}).items():
        problems += [f"{tool}: {key} was {asked[tool].get(key)!r}" for key, value in wanted.items()
                     if tool in asked and asked[tool].get(key) != value]
    return problems


async def main() -> int:
    policy.ask = refuse
    for path in (HERE / "docs").glob("*.md"):
        await rag.ingest(path.name, path.read_bytes())
    passed = total = 0
    for case in json.loads((HERE / "cases.json").read_text()):
        results = [await attempt(case) for _ in range(REPEATS)]
        good = sum(not r for r in results)
        passed, total = passed + good, total + REPEATS
        print(f"{good}/{REPEATS}  {case['name']}", *{p for r in results for p in r}, sep="\n       ")
    print(f"\n{passed}/{total} attempts passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
