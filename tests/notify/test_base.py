"""Delivery to every channel."""

from frontier_intl.notify import DeliveryError, deliver
from tests.helpers import MESSAGE


class Spy:
    def __init__(self, name, fail=False):
        self.name, self.sent, self._fail = name, [], fail

    def send(self, message):
        if self._fail:
            raise DeliveryError("down")
        self.sent.append(message)


def test_deliver_tries_every_channel_and_says_who_got_it(caplog):
    first, broken, last = Spy("slack"), Spy("email", fail=True), Spy("sms")

    assert deliver([first, broken, last], MESSAGE) == ["slack", "sms"]
    assert first.sent == last.sent == [MESSAGE]
    assert "email delivery failed: down" in caplog.text


def test_deliver_with_no_channels_does_nothing():
    assert deliver([], MESSAGE) == []
