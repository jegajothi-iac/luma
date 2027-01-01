"""A mail connector that can read mail and save drafts. It has no way to send."""
import datetime as dt
import email
import imaplib
import os
import time
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("mail")


@contextmanager
def mailbox(readonly: bool = True):
    try:
        imap = imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], timeout=20)
    except OSError as e:
        raise ToolError(f"The mail server could not be reached: {e}") from None
    try:
        imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
        imap.select("INBOX", readonly=readonly)
        yield imap
    except imaplib.IMAP4.error as e:
        raise ToolError(f"The mail server refused: {e}") from None
    finally:
        imap.logout()


def fetch(imap, uid: str, part: str) -> EmailMessage:
    _, data = imap.uid("fetch", uid, part)
    raw = next((item[1] for item in data if isinstance(item, tuple)), b"")
    return email.message_from_bytes(raw, policy=policy.default)


@mcp.tool()
def recent_mail(days: int = 2, limit: int = 15) -> str:
    """List recent inbox mail, newest first: number, sender, subject, date."""
    since = (dt.date.today() - dt.timedelta(days=max(0, min(days, 30)))).strftime("%d-%b-%Y")
    with mailbox() as imap:
        _, data = imap.uid("search", None, "SINCE", since)
        lines = []
        for uid in reversed(data[0].decode().split()[-max(1, min(limit, 30)):]):
            m = fetch(imap, uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            lines.append(f"{uid} | {m['from']} | {m['subject']} | {m['date']}")
    return "\n".join(lines) or "No mail in that period."


@mcp.tool()
def read_mail(number: str) -> str:
    """Read one message, using the number from recent_mail."""
    if not number.isdigit():
        return "The number must contain only digits."
    with mailbox() as imap:
        m = fetch(imap, number, "(BODY.PEEK[])")
    body = m.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else "(no text)"
    return f"From: {m['from']}\nSubject: {m['subject']}\nDate: {m['date']}\n\n{text[:8000]}"


@mcp.tool()
def save_draft(to: str, subject: str, body: str) -> str:
    """Save an email draft. The user reads it and sends it from their own mail app."""
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = os.environ["IMAP_USER"], to, subject
    m.set_content(body)
    folder = os.environ.get("IMAP_DRAFTS") or "Drafts"
    with mailbox() as imap:
        status, _ = imap.append(f'"{folder}"', "\\Draft",
                                imaplib.Time2Internaldate(time.time()), m.as_bytes())
    return "Draft saved." if status == "OK" else "The mail server refused the draft."


if __name__ == "__main__":
    mcp.run()
