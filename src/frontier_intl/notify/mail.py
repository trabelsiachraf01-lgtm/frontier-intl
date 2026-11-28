"""Email over SMTP."""

import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage

from markdown_it import MarkdownIt

from .base import DeliveryError, Message

DEFAULT_PORTS = {"starttls": 587, "ssl": 465, "none": 25}


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    sender: str
    security: str = "starttls"  # starttls, ssl or none
    port: int = 587
    user: str | None = None
    password: str = ""


def connect_smtp(settings: SmtpSettings) -> smtplib.SMTP:
    connect = smtplib.SMTP_SSL if settings.security == "ssl" else smtplib.SMTP
    return connect(settings.host, settings.port, timeout=20)


_MARKDOWN = MarkdownIt("commonmark", {"html": False, "linkify": False})
_STYLE = (
    "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.55;"
    "color:#1f2328;max-width:640px;margin:0 auto;padding:8px"
)


def as_html(text: str) -> str:
    """The message's markdown as a simple, readable HTML email. Raw HTML in it is escaped."""
    return f'<!doctype html><html><body><div style="{_STYLE}">{_MARKDOWN.render(text)}</div></body></html>'


class EmailChannel:
    name = "email"

    def __init__(
        self,
        settings: SmtpSettings,
        recipients: list[str],
        connect: Callable[[SmtpSettings], smtplib.SMTP] = connect_smtp,
    ):
        self.settings = settings
        self.recipients = recipients
        self._connect = connect

    def send(self, message: Message) -> None:
        try:
            email = EmailMessage()  # inside the try: a bad address raises ValueError right here
            email["Subject"] = message.subject
            email["From"] = self.settings.sender
            email["To"] = ", ".join(self.recipients)
            plain = message.text + (f"\n\n---\n\n{message.details}" if message.details else "")
            email.set_content(plain)
            email.add_alternative(as_html(plain), subtype="html")  # mail apps show this; the plain text stays
            with self._connect(self.settings) as smtp:
                if self.settings.security == "starttls":
                    smtp.starttls()
                if self.settings.user:
                    smtp.login(self.settings.user, self.settings.password)
                smtp.send_message(email)
        except (smtplib.SMTPException, OSError, ValueError) as error:  # ValueError: a bad header
            raise DeliveryError(str(error)) from None
