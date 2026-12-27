"""One mailbox over IMAP and SMTP, with only the operations that an email agent needs."""

from __future__ import annotations

import imaplib
import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Callable, Iterator

TIMEOUT_SECONDS = 60
MAX_MESSAGE_BYTES = 1_000_000
# IMAP wants English month names, so strftime is no use: it follows the locale.
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class MailError(RuntimeError):
    """The mail server refused a command."""


@dataclass(frozen=True)
class MailAccount:
    address: str
    username: str
    password: str
    imap_host: str
    smtp_host: str
    # The name our own mail provider writes at the start of its Authentication-Results header
    auth_server: str = ""

    @contextmanager
    def open(self) -> Iterator["Mailbox"]:
        connection = imaplib.IMAP4_SSL(self.imap_host, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_SECONDS)
        try:
            connection.login(self.username, self.password)
            yield Mailbox(connection)
        finally:
            try:
                connection.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    def send(self, message: EmailMessage) -> None:
        with smtplib.SMTP_SSL(self.smtp_host, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context()) as smtp:
            smtp.login(self.username, self.password)
            smtp.send_message(message)


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Mailbox:
    """A logged-in IMAP connection. Messages are addressed by UID in the selected folder."""

    def __init__(self, connection: Any) -> None:
        self._imap = connection
        self._keywords_allowed = False

    def _run(self, command: Callable[..., tuple[str, list[Any]]], *args: Any) -> list[Any]:
        status, data = command(*args)
        if status != "OK":
            raise MailError(f"{getattr(command, '__name__', 'command')} was refused: {data!r}"[:300])
        return data

    def ensure_folder(self, folder: str) -> None:
        if self._run(self._imap.list, '""', _quote(folder)) == [None]:
            self._run(self._imap.create, _quote(folder))
            self._imap.subscribe(_quote(folder))  # some mail apps show only subscribed folders

    def drafts_folder(self) -> str:
        for line in self._run(self._imap.list):
            match = re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) (.+)$', line) if isinstance(line, bytes) else None
            if match and rb"\drafts" in match[1].lower().split():
                name = match[2].decode()
                return re.sub(r"\\(.)", r"\1", name[1:-1]) if name.startswith('"') else name
        return "Drafts"

    def select(self, folder: str) -> None:
        self._run(self._imap.select, _quote(folder))
        flags = self._imap.response("PERMANENTFLAGS")[1]
        self._keywords_allowed = any(flag and rb"\*" in flag for flag in flags)

    def _flag(self, marker: str) -> str:
        # Every server knows \Answered. It also means that a person has already replied.
        return marker if self._keywords_allowed else "\\Answered"

    def unmarked(self, marker: str, days: int | None = None) -> list[str]:
        """UIDs without the marker, oldest first, optionally only those of the last days."""
        criteria = ["UNDELETED", *(("UNKEYWORD", marker) if self._keywords_allowed else ("UNANSWERED",))]
        if days is not None:
            since = datetime.now(timezone.utc) - timedelta(days=days)
            criteria += ["SINCE", f"{since.day}-{MONTHS[since.month - 1]}-{since.year}"]
        data = self._run(self._imap.uid, "SEARCH", *criteria)
        return sorted((data[0] or b"").decode().split(), key=int)

    def contains(self, folder: str, message_id: str) -> bool:
        """Whether a message with this Message-ID is in the folder. Selects the folder."""
        self.select(folder)
        return bool((self._run(self._imap.uid, "SEARCH", "HEADER", "Message-ID", f'"{message_id}"')[0] or b"").split())

    def mark(self, uid: str, marker: str) -> None:
        """Set the marker and make sure that the server kept it."""
        flag = self._flag(marker)
        self._run(self._imap.uid, "STORE", uid, "+FLAGS", f"({flag})")
        data = self._run(self._imap.uid, "FETCH", uid, "(FLAGS)")
        if flag.lower().encode() not in b" ".join(d for d in data if isinstance(d, bytes)).lower():
            raise MailError("the mail server does not keep the marker for handled emails")

    def _fetch(self, uid: str, part: str) -> bytes:
        for item in self._run(self._imap.uid, "FETCH", uid, f"({part})"):
            if isinstance(item, tuple):
                return item[1]
        raise MailError("the email is no longer there")

    def headers(self, uid: str) -> bytes:
        return self._fetch(uid, "BODY.PEEK[HEADER]")

    def message(self, uid: str) -> bytes:
        return self._fetch(uid, f"BODY.PEEK[]<0.{MAX_MESSAGE_BYTES}>")

    def add(self, folder: str, message: EmailMessage, flags: str = "") -> None:
        content = message.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        self._run(self._imap.append, _quote(folder), flags, imaplib.Time2Internaldate(time.time()), content)

    def delete(self, uid: str) -> None:
        self._run(self._imap.uid, "STORE", uid, "+FLAGS", "(\\Deleted)")
        self._run(self._imap.expunge)
