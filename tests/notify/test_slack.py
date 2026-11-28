"""The Slack channel.

Nothing here touches the network: the Slack transport is a fake passed in."""

import httpx
import pytest

from frontier_intl.notify import DeliveryError, Message
from frontier_intl.notify.slack import SlackChannel, to_mrkdwn
from tests.helpers import MESSAGE


def slack(handler):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return SlackChannel(http, "https://hooks.test/services/SECRET")


def test_slack_posts_the_text_as_json():
    seen = []

    def handler(request):
        seen.append((str(request.url), request.content))
        return httpx.Response(200)

    slack(handler).send(MESSAGE)
    assert seen == [("https://hooks.test/services/SECRET", b'{"text":"*Subject line*\\n\\nBody text"}')]


def test_slack_formats_a_digest_message_with_a_bold_title_bullets_and_a_link():
    message = Message(
        subject="Research team briefing: 2026-11-07",
        text="Research team briefing: 2026-11-07\n\n- Codex & friends added <controls>.\n- Second point.\n\n"
        "Open the digest: https://board.test/digests/4",
    )
    assert to_mrkdwn(message) == (
        "*Research team briefing: 2026-11-07*\n\n"
        "\u2022 Codex &amp; friends added &lt;controls&gt;.\n\u2022 Second point.\n\n"
        "<https://board.test/digests/4|Open the digest>"
    )


def test_slack_keeps_an_older_style_alert_readable():
    message = Message(
        subject="Team briefing is ready with 1 new source",
        text="Team briefing is ready with 1 new source:\n- Lab: Title (https://x.test/a)",
    )
    assert to_mrkdwn(message) == "*Team briefing is ready with 1 new source*\n\n\u2022 Lab: Title (https://x.test/a)"


def test_slack_errors_never_expose_the_webhook_url():
    with pytest.raises(DeliveryError) as raised:
        slack(lambda _: httpx.Response(500)).send(MESSAGE)
    assert str(raised.value) == "HTTP 500"


def test_slack_connection_errors_are_wrapped_without_the_url():
    def refuse(request):
        raise httpx.ConnectError("refused at https://hooks.test/services/SECRET", request=request)

    with pytest.raises(DeliveryError) as raised:
        slack(refuse).send(MESSAGE)
    assert str(raised.value) == "ConnectError"
