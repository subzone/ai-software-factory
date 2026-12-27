"""Try the mailbox settings that a person typed, and list the folders to choose from."""

import imaplib
import ipaddress
import re
import smtplib
import socket
import ssl

TIMEOUT_SECONDS = 15


class MailboxProblem(Exception):
    """What is wrong with the settings, in words for the person who typed them."""


def _public_address(host: str) -> str:
    """The address to connect to. Refuses addresses inside the cluster or the local network: anyone who can sign in can type a host."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        raise MailboxProblem(f"There is no server called {host}. Check the spelling.") from None
    if not found or not all(ipaddress.ip_address(address).is_global for address in found):
        raise MailboxProblem(f"{host} is not a public mail server.")
    return min(found, key=lambda address: (":" in address, address))  # IPv4 first: the cluster has no IPv6


# Both connect to the address that was checked. Looking the name up again could give a different, private one.
# The certificate must still match the name.
class _Imap(imaplib.IMAP4_SSL):
    def __init__(self, host: str, address: str, context: ssl.SSLContext) -> None:
        self._address = address
        super().__init__(host, ssl_context=context, timeout=TIMEOUT_SECONDS)

    def _create_socket(self, timeout: float | None) -> ssl.SSLSocket:
        connection = socket.create_connection((self._address, self.port), timeout)
        return self.ssl_context.wrap_socket(connection, server_hostname=self.host)


class _Smtp(smtplib.SMTP_SSL):
    def __init__(self, host: str, address: str, context: ssl.SSLContext) -> None:
        self._address = address
        super().__init__(host, timeout=TIMEOUT_SECONDS, context=context)

    def _get_socket(self, host: str, port: int, timeout: float) -> ssl.SSLSocket:
        return super()._get_socket(self._address, port, timeout)


def folder_names(lines: list) -> list[str]:
    names = []
    for line in lines:
        match = re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) (.+)$', line) if isinstance(line, bytes) else None
        if not match or rb"\noselect" in match[1].lower():
            continue
        name = match[2].decode("ascii", errors="replace")
        name = re.sub(r"\\(.)", r"\1", name[1:-1]) if name.startswith('"') else name
        if re.fullmatch(r"[A-Za-z0-9 ._/-]{1,100}", name) and not name.startswith("Agent "):
            names.append(name)
    return sorted(names, key=lambda name: (name.upper() != "INBOX", name.lower()))


def check_mailbox(username: str, password: str, imap_host: str, smtp_host: str) -> list[str]:
    """Sign in to both servers. Returns the folders, or raises MailboxProblem."""
    imap_address, smtp_address = _public_address(imap_host), _public_address(smtp_host)
    context = ssl.create_default_context()
    try:
        imap = _Imap(imap_host, imap_address, context)
    except OSError as exc:
        raise MailboxProblem(f"{imap_host} can't be reached for reading email (IMAP, port 993).") from exc
    try:
        imap.login(username, password)
        folders = folder_names(imap.list()[1])
    except imaplib.IMAP4.error as exc:
        raise MailboxProblem("The mail server refused this address and password. "
                             "Many providers need an app password instead of your normal one.") from exc
    except (OSError, UnicodeError) as exc:
        raise MailboxProblem(f"The connection to {imap_host} failed. Please try again.") from exc
    finally:
        try:
            imap.logout()
        except (OSError, imaplib.IMAP4.error):
            pass
    try:
        with _Smtp(smtp_host, smtp_address, context) as smtp:
            smtp.login(username, password)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailboxProblem("Reading email works, but the server for sending refused the password.") from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise MailboxProblem(f"{smtp_host} can't be reached for sending email (SMTP, port 465).") from exc
    return folders
