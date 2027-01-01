"""Run Python written by the model, inside a locked-down Docker container."""
import asyncio
import uuid

from pydantic import Field

from app.tools import Args, ToolError, tool

LIMITS = [
    "--network", "none",                 # cannot send anything anywhere
    "--read-only", "--tmpfs", "/tmp:size=64m",
    "--memory", "512m", "--cpus", "1", "--pids-limit", "64",
    "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
    "--user", "65534:65534",             # nobody
]


class RunPythonArgs(Args):
    code: str = Field(max_length=10_000, description="A complete script. Print what you want to see.")


@tool(risk="write", untrusted=True, timeout=60)
async def run_python(args: RunPythonArgs) -> str:
    """Run a short Python script for data work or longer calculations.
    It has the standard library only: no internet, and no access to the user's files."""
    name = f"assistant-{uuid.uuid4().hex[:12]}"
    process = await asyncio.create_subprocess_exec(
        "docker", "run", "--rm", "-i", "--name", name, *LIMITS, "python:3.12-slim", "python", "-",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(args.code.encode()), 45)
    except TimeoutError:
        killer = await asyncio.create_subprocess_exec("docker", "kill", name)
        await killer.wait()
        raise ToolError("The script ran for more than 45 seconds and was stopped.") from None
    return f"Exit code {process.returncode}\n{output.decode(errors='replace')[:8000]}"
