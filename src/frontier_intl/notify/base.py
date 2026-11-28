"""What the alert code needs to know about delivery: a message, a channel, and a loop over them."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from ..logger import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class Message:
    subject: str
    text: str
    details: str = ""  # longer content that only some channels include, such as the digest itself


class DeliveryError(Exception):
    """A channel could not send. Its message is safe to log, so it never carries a secret."""


class Channel(Protocol):
    name: str

    def send(self, message: Message) -> None: ...


def deliver(channels: Iterable[Channel], message: Message) -> list[str]:
    """Send to every channel. One failing never stops the others. Returns who got it."""
    delivered = []
    for channel in channels:
        try:
            channel.send(message)
        except DeliveryError as error:
            log.error("%s delivery failed: %s", channel.name, error)
        else:
            delivered.append(channel.name)
    return delivered
