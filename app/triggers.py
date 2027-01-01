"""What can wake a job: the clock, a new file, something new to read, or another program.

Nothing in this file calls a model, so looking around costs nothing."""
import asyncio
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from app import config, policy
from app.rag import MAX_BYTES, read_text
from app.tools import TOOLS, ToolError

INBOX = config.DATA / "inbox"
INBOX.mkdir(exist_ok=True)
CHECK_MINUTES = 10  # how often a "change" job looks
NEVER = datetime.max
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAYS = [name[:3] for name in DAY_NAMES]
CLOCK = re.compile(r"(?:(daily)|(weekdays)|weekly (mon|tue|wed|thu|fri|sat|sun)[a-z]*"
                   r"|monthly ([1-9]|1\d|2[0-8])) ([01]?\d|2[0-3]):([0-5]\d)")
HELP = ("'once tomorrow HH:MM', 'once monday HH:MM' (only the next Monday; any day name works), 'once YYYY-MM-DD "
        "HH:MM', 'daily HH:MM', 'weekdays HH:MM' (Monday to Friday), 'weekly friday HH:MM' (every Friday; any day "
        "name works), 'monthly 1 HH:MM' (day 1 to 28), 'every N minutes' (30 or more), 'new file' (a file lands in "
        "the inbox folder), 'change' (a reading tool returns something new), 'webhook' (a script, program or device "
        "reports to you; this needs no tool)")


def resolve(trigger: str, now: datetime) -> str:
    """Turn 'once tomorrow 18:00' or 'once monday 8:15' into a date. Code counts days better than a model."""
    trigger = re.sub(r" (\d:\d\d)$", r" 0\1", " ".join(trigger.lower().split()))
    m = re.fullmatch(r"once (?:next )?(today|tomorrow|mon|tue|wed|thu|fri|sat|sun)[a-z]* (\d\d:\d\d)", trigger)
    if not m:
        return trigger
    day = now if m[1] == "today" else now + timedelta(days=1)
    while m[1] in DAYS and DAYS[day.weekday()] != m[1]:
        day += timedelta(days=1)
    return f"once {day:%Y-%m-%d} {m[2]}"


def next_time(trigger: str, after: datetime) -> datetime:
    """When to look at a job next. Raises ValueError if the trigger is not one we know."""
    if trigger == "webhook":
        return NEVER
    if trigger == "new file":
        return after  # look in every round
    if trigger == "change":
        return after + timedelta(minutes=CHECK_MINUTES)
    if (m := re.fullmatch(r"every (\d{1,5}) minutes", trigger)) and int(m[1]) >= 30:
        return after + timedelta(minutes=int(m[1]))
    if m := re.fullmatch(r"once (\d{4}-\d\d-\d\d)[ t](\d\d:\d\d)", trigger):
        when = datetime.fromisoformat(f"{m[1]} {m[2]}")
        return when if when > after else NEVER
    if not (m := CLOCK.fullmatch(trigger)):
        raise ValueError(f"The trigger must be one of: {HELP}")

    def fits(day: datetime) -> bool:
        return bool(m[1] or (m[2] and day.weekday() < 5) or (m[3] and DAYS[day.weekday()] == m[3])
                    or (m[4] and day.day == int(m[4])))

    when = after.replace(hour=int(m[5]), minute=int(m[6]), second=0, microsecond=0)
    while when <= after or not fits(when):
        when += timedelta(days=1)
    return when


def check_day(trigger: str, request: str, now: datetime) -> None:
    """Models mix up days. Compare the trigger with the day the user named, before the card appears."""
    request, first, clock = request.lower(), next_time(trigger, now), trigger.split()[-1]
    named = [n for n, name in enumerate(DAY_NAMES) if re.search(rf"\b{name}s?\b", request)]
    better = trigger
    if trigger.startswith("once") and re.search(rf"\b({'|'.join(DAY_NAMES)})s\b", request):  # "Fridays at five"
        better = f"weekly {DAYS[first.weekday()]} {clock}"
    elif trigger.startswith("once"):
        day = now + timedelta(days=2 if "day after tomorrow" in request else 1)
        if "tomorrow" in request and first.date() != day.date() and first.weekday() not in named:
            better = f"once {day:%Y-%m-%d} {clock}"
        elif "tomorrow" not in request and len(named) == 1 and first.weekday() != named[0]:
            better = f"once {DAY_NAMES[named[0]]} {clock}"
    elif (len(named) == 1 and trigger.startswith(("daily", "week"))
          and not re.search(r"weekday|daily|(every|each) (single )?(day|morning|evening|night)", request)):
        better = f"weekly {DAYS[named[0]]} {clock}"
    if better != trigger:
        raise ValueError(f"'{trigger}' starts on {first:%A %d %B}, which is not the day in the request. "
                         f"Call this tool again with the trigger '{better}'.")


async def first_state(job: dict) -> str:
    """What is already there when a job is created. Only later arrivals count as news."""
    if job["trigger"] == "new file":
        return json.dumps(dict.fromkeys(inbox(), True))
    if job["trigger"] == "change":
        return await read_watched(job)
    return ""


async def look(job: dict) -> tuple[list[tuple[str, str]], str]:
    """Return what happened, as (cause, text) pairs, and the state to remember for next time."""
    if job["trigger"] == "new file":
        return await new_files(job)
    if job["trigger"] == "change":
        return await new_lines(job)
    return [("the clock", "")], ""


# ---------- a new file in data/inbox ----------

def inbox() -> dict[str, Path]:
    """Every file in the inbox, under a key that changes whenever the file does."""
    found = {}
    for path in sorted(INBOX.iterdir()):
        if path.is_file() and not path.is_symlink() and not path.name.startswith("."):
            info = path.stat()
            found[f"{path.name}|{info.st_size}|{info.st_mtime_ns}"] = path
    return found


async def new_files(job: dict) -> tuple[list[tuple[str, str]], str]:
    known, state, events = json.loads(job["state"]), {}, []
    for key, path in inbox().items():
        # A key must look the same in two rounds. Until then the file may still be copying.
        state[key] = key in known
        if known.get(key) is False:
            events.append(("a new file", await describe(path)))
    return events, json.dumps(state)


async def describe(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ValueError("It is larger than 20 MB.")
        text = await asyncio.to_thread(lambda: read_text(path.name, path.read_bytes()))
    except (ValueError, OSError) as e:
        text = f"(The content could not be read. {e})"
    return f"File name: {re.sub(r'[^\w .-]', '_', path.name)[-120:]}\n\n{text[:8000]}"


# ---------- something new in what a reading tool returns ----------

async def read_watched(job: dict) -> str:
    watch = json.loads(job["watch"])
    tool = TOOLS.get(watch["tool"])
    if tool is None:
        raise ToolError(f"The tool {watch['tool']} is not available.")
    args = tool.check(watch["args"])
    if policy.decide(tool, args, policy.Context("", "job", lambda event: None)) != "allow":
        raise ToolError("I may only watch what I can read without asking. Allow that website first.")
    return await asyncio.wait_for(tool.run(args), tool.timeout)


async def new_lines(job: dict) -> tuple[list[tuple[str, str]], str]:
    text = await read_watched(job)
    old = set(job["state"].splitlines())
    fresh = "\n".join(line for line in text.splitlines() if line.strip() and line not in old)
    return ([("something new", f"These lines are new:\n{fresh[:8000]}")] if fresh else []), text
