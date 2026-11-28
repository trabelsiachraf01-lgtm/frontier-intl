"""The email channel.

The SMTP connection is a fake passed in."""

import smtplib

import pytest

from frontier_intl.notify import DeliveryError, Message
from frontier_intl.notify.mail import EmailChannel, SmtpSettings, connect_smtp
from tests.helpers import MESSAGE

SETTINGS = SmtpSettings(host="mail.test", sender="bot@example.test", user="bot@example.test", password="secret")


class FakeSmtp:
    def __init__(self, fail_with=None):
        self.calls, self.messages, self._fail_with = [], [], fail_with

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message):
        if self._fail_with:
            raise self._fail_with
        self.messages.append(message)


def email(settings=SETTINGS, smtp=None, recipients=("alice@example.test", "bob@example.test")):
    smtp = smtp or FakeSmtp()
    return EmailChannel(settings, list(recipients), connect=lambda _: smtp), smtp


def test_email_carries_the_text_and_then_the_details():
    channel, smtp = email()
    channel.send(MESSAGE)

    (sent,) = smtp.messages
    assert sent["Subject"] == "Subject line"
    assert sent["From"] == "bot@example.test"
    assert sent["To"] == "alice@example.test, bob@example.test"
    assert sent.get_body(preferencelist=("plain",)).get_content() == "Body text\n\n---\n\nDigest text\n"


def test_email_without_details_is_just_the_text():
    channel, smtp = email()
    channel.send(Message(subject="s", text="only text"))
    assert smtp.messages[0].get_body(preferencelist=("plain",)).get_content() == "only text\n"


def test_starttls_comes_before_login():
    channel, smtp = email()
    channel.send(MESSAGE)
    assert smtp.calls == ["starttls", ("login", "bot@example.test", "secret")]


@pytest.mark.parametrize("security", ["ssl", "none"])
def test_other_security_modes_do_not_start_tls(security):
    channel, smtp = email(SmtpSettings("mail.test", "bot@example.test", security=security))
    channel.send(MESSAGE)
    assert smtp.calls == []  # and no login either, since there is no user


def test_smtp_failures_are_wrapped():
    for failure in (smtplib.SMTPException("mailbox full"), OSError("network down")):
        channel, _ = email(smtp=FakeSmtp(fail_with=failure))
        with pytest.raises(DeliveryError, match=str(failure)):
            channel.send(MESSAGE)


def test_a_failure_to_connect_is_wrapped():
    def refuse(settings):
        raise ConnectionRefusedError("no route")

    with pytest.raises(DeliveryError, match="no route"):
        EmailChannel(SETTINGS, ["alice@example.test"], connect=refuse).send(MESSAGE)


def test_a_bad_header_is_wrapped_not_raised():
    channel, _ = email(recipients=("alice@example.test\r\nBcc: someone@else.test",))
    with pytest.raises(DeliveryError):
        channel.send(MESSAGE)


def test_connect_picks_the_smtp_class_for_the_security_mode(monkeypatch):
    made = []

    class Plain:
        def __init__(self, host, port, timeout):
            made.append((type(self).__name__, host, port))

    class Secure(Plain):
        pass

    monkeypatch.setattr(smtplib, "SMTP", Plain)
    monkeypatch.setattr(smtplib, "SMTP_SSL", Secure)

    connect_smtp(SmtpSettings("mail.test", "a@b", security="starttls", port=587))
    connect_smtp(SmtpSettings("mail.test", "a@b", security="ssl", port=465))
    assert made == [("Plain", "mail.test", 587), ("Secure", "mail.test", 465)]


def test_email_has_an_html_version_of_the_markdown_with_raw_html_escaped():
    channel, smtp = email()
    message = Message(
        subject="S", text="**Headline**\n\n- one [1](https://x.test)", details="## Story\n\n<script>x</script>"
    )
    channel.send(message)

    sent = smtp.messages[0]
    html = sent.get_body(preferencelist=("html",)).get_content()
    assert "<strong>Headline</strong>" in html and "<h2>Story</h2>" in html
    assert '<a href="https://x.test">1</a>' in html
    assert "<script>" not in html
    assert "**Headline**" in sent.get_body(preferencelist=("plain",)).get_content()
