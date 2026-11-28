"""Builds each audience's channels from the environment: the one place alert settings are read."""

from collections.abc import Iterable, Mapping

import httpx

from ..logger import get_logger
from .base import Channel
from .mail import DEFAULT_PORTS, EmailChannel, SmtpSettings
from .slack import SlackChannel

log = get_logger(__name__)


def smtp_settings(env: Mapping[str, str]) -> SmtpSettings:
    """Raises ValueError, with a message that names the setting, if the SMTP settings are unusable."""
    host, user = env.get("SMTP_HOST"), env.get("SMTP_USER") or None
    sender = env.get("SMTP_FROM") or user
    security = env.get("SMTP_SECURITY", "starttls").lower()
    if not host or not sender:
        raise ValueError("SMTP_HOST and SMTP_FROM (or SMTP_USER) must be set")
    if security not in DEFAULT_PORTS:
        raise ValueError(f"SMTP_SECURITY must be starttls, ssl or none, not {security!r}")
    port = int(env.get("SMTP_PORT") or DEFAULT_PORTS[security])
    return SmtpSettings(host, sender, security, port, user, env.get("SMTP_PASSWORD", ""))


def load_channels(env: Mapping[str, str], http: httpx.Client, audiences: Iterable[str]) -> dict[str, list[Channel]]:
    """The channels set up for each audience. A broken channel is logged and left out, so the
    daily run and the board carry on without it."""
    emailing = any(env.get(f"ALERT_EMAIL_{key.upper()}") for key in audiences)
    smtp = None
    if emailing:
        try:
            smtp = smtp_settings(env)
        except ValueError as error:
            log.error("email alerts are off: %s", error)

    channels: dict[str, list[Channel]] = {}
    for key in audiences:
        found: list[Channel] = []
        if url := env.get(f"ALERT_WEBHOOK_{key.upper()}"):
            found.append(SlackChannel(http, url))
        recipients = [a.strip() for a in env.get(f"ALERT_EMAIL_{key.upper()}", "").split(",") if a.strip()]
        if recipients and smtp is not None:
            found.append(EmailChannel(smtp, recipients))
        channels[key] = found
    log.info(
        "alert channels: %s",
        "; ".join(f"{k}: {', '.join(c.name for c in v) or 'the board only'}" for k, v in channels.items()),
    )
    return channels
