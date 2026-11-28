"""Channels from settings: settings are plain dicts, never the real environment."""

import httpx
import pytest

from frontier_intl.notify import load_channels

AUDIENCES = ("ai_team", "research")


HTTP = httpx.Client()  # only handed to channels, never used to send


def names(channels):
    return {key: [channel.name for channel in found] for key, found in channels.items()}


def test_nothing_configured_means_the_board_only():
    assert names(load_channels({}, HTTP, AUDIENCES)) == {"ai_team": [], "research": []}


def test_each_audience_gets_only_its_own_channels():
    env = {
        "ALERT_WEBHOOK_AI_TEAM": "https://hooks.test/a",
        "ALERT_EMAIL_RESEARCH": "eng@example.test",
        "SMTP_HOST": "mail.test",
        "SMTP_FROM": "bot@example.test",
    }
    assert names(load_channels(env, HTTP, AUDIENCES)) == {"ai_team": ["slack"], "research": ["email"]}


def test_an_audience_can_have_both():
    env = {
        "ALERT_WEBHOOK_AI_TEAM": "https://hooks.test/a",
        "ALERT_EMAIL_AI_TEAM": "alice@example.test",
        "SMTP_HOST": "mail.test",
        "SMTP_USER": "bot@example.test",
    }
    assert names(load_channels(env, HTTP, AUDIENCES))["ai_team"] == ["slack", "email"]


def test_recipients_are_split_and_trimmed():
    env = {"ALERT_EMAIL_AI_TEAM": " alice@example.test, bob@example.test ,, ", "SMTP_HOST": "h", "SMTP_FROM": "f@x"}
    (channel,) = load_channels(env, HTTP, AUDIENCES)["ai_team"]
    assert channel.recipients == ["alice@example.test", "bob@example.test"]


@pytest.mark.parametrize(
    "extra, security, port",
    [
        ({}, "starttls", 587),
        ({"SMTP_SECURITY": "SSL"}, "ssl", 465),
        ({"SMTP_SECURITY": "none"}, "none", 25),
        ({"SMTP_SECURITY": "none", "SMTP_PORT": "2525"}, "none", 2525),
    ],
)
def test_smtp_defaults_follow_the_security_mode(extra, security, port):
    env = {
        "ALERT_EMAIL_AI_TEAM": "alice@example.test",
        "SMTP_HOST": "mail.test",
        "SMTP_USER": "bot@example.test",
    } | extra
    (channel,) = load_channels(env, HTTP, AUDIENCES)["ai_team"]
    assert (channel.settings.security, channel.settings.port) == (security, port)
    assert channel.settings.sender == "bot@example.test"  # SMTP_FROM defaults to SMTP_USER
    assert channel.settings.password == ""


@pytest.mark.parametrize(
    "smtp, complaint",
    [
        ({}, "SMTP_HOST"),
        ({"SMTP_HOST": "mail.test"}, "SMTP_FROM"),
        ({"SMTP_HOST": "mail.test", "SMTP_FROM": "a@b", "SMTP_SECURITY": "tls"}, "starttls, ssl or none"),
        ({"SMTP_HOST": "mail.test", "SMTP_FROM": "a@b", "SMTP_PORT": "abc"}, "invalid literal"),
    ],
)
def test_broken_email_settings_turn_email_off_but_not_slack(smtp, complaint, caplog):
    env = {"ALERT_WEBHOOK_AI_TEAM": "https://hooks.test/a", "ALERT_EMAIL_AI_TEAM": "alice@example.test"} | smtp

    channels = load_channels(env, HTTP, AUDIENCES)

    assert names(channels)["ai_team"] == ["slack"]
    assert "email alerts are off" in caplog.text and complaint in caplog.text


def test_smtp_settings_alone_are_ignored_without_recipients(caplog):
    channels = load_channels({"SMTP_PORT": "abc"}, HTTP, AUDIENCES)  # would be invalid, but unused
    assert names(channels) == {"ai_team": [], "research": []}
    assert "email alerts are off" not in caplog.text


def test_the_loaded_channels_are_logged(caplog):
    caplog.set_level("INFO")
    load_channels({"ALERT_WEBHOOK_RESEARCH": "https://hooks.test/a"}, HTTP, AUDIENCES)
    assert "ai_team: the board only; research: slack" in caplog.text
