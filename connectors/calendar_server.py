"""A read-only calendar connector. Works with any calendar that has a private iCal link."""
import datetime as dt
import logging
import os

import httpx
import icalendar
import recurring_ical_events
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("calendar")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its lines would log the secret link


@mcp.tool()
def list_events(start_date: str = "today", days: int = 7) -> str:
    """List calendar events. start_date is YYYY-MM-DD or today. days is how many days to cover, 1 to 31."""
    try:
        first = dt.date.today() if start_date == "today" else dt.date.fromisoformat(start_date)
    except ValueError:
        raise ToolError("start_date must be today or look like 2027-01-31.") from None
    last = first + dt.timedelta(days=max(1, min(days, 31)))
    url = os.environ["CALENDAR_ICS_URL"].replace("webcal://", "https://", 1)
    try:
        reply = httpx.get(url, timeout=20, follow_redirects=True)
    except httpx.HTTPError:
        raise ToolError("The calendar could not be reached.") from None
    if reply.status_code != 200:
        raise ToolError(f"The calendar could not be read (status {reply.status_code}).")
    calendar = icalendar.Calendar.from_ical(reply.content)
    events = recurring_ical_events.of(calendar).between(first, last)
    lines = [f"{e['DTSTART'].dt} to {e['DTEND'].dt if 'DTEND' in e else '?'}: "
             f"{e.get('SUMMARY', '(no title)')} {e.get('LOCATION', '')}".strip()
             for e in events]
    return "\n".join(sorted(lines)) or "No events in that period."


if __name__ == "__main__":
    mcp.run()
