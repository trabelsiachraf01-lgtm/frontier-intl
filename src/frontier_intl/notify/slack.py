"""Slack, through an incoming webhook (Mattermost takes the same body)."""

import re

import httpx

from .base import DeliveryError, Message

BOARD_LINK = re.compile(r"^Open the digest: (\S+)$", re.MULTILINE)


def to_mrkdwn(message: Message) -> str:
    """Slack's formatting for a message: a bold subject, bullets as dots, the board link as a link.

    The text is escaped first, as Slack treats & < > as markup. (Mattermost reads the same.)
    """

    def escape(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    body = message.text
    if body.startswith(message.subject):  # a digest's text repeats its title
        body = body[len(message.subject) :].lstrip(":\n ")
    body = escape(body)
    body = re.sub(r"^- ", "\u2022 ", body, flags=re.MULTILINE)
    body = BOARD_LINK.sub(lambda match: f"<{match.group(1)}|Open the digest>", body)
    return f"*{escape(message.subject)}*\n\n{body}"


class SlackChannel:
    name = "slack"

    def __init__(self, http: httpx.Client, url: str):
        self._http = http
        self._url = url

    def send(self, message: Message) -> None:
        try:
            self._http.post(self._url, json={"text": to_mrkdwn(message)}).raise_for_status()
        except httpx.HTTPStatusError as error:
            # httpx's own message includes the URL, and the webhook URL is a secret
            raise DeliveryError(f"HTTP {error.response.status_code}") from None
        except httpx.HTTPError as error:
            raise DeliveryError(type(error).__name__) from None
