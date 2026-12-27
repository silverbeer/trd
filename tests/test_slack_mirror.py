"""The Slack mirror of the Telegram channel (SB-2327)."""

import json
import logging

import httpx
import pytest

from trd.notify.telegram import CHANNEL, PRIVATE, SLACK_MIRROR_ENV, TelegramNotifier

WEBHOOK = "https://hooks.slack.com/services/T000TEST/B000TEST/abcdefTESTxyz"


class Calls(list):
    """Requests seen, plus the status Slack answers with."""

    slack_status = 200


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    """Every request, as (host, json body); Slack answers `slack_status`."""
    seen = Calls()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, json.loads(request.content)))
        if request.url.host == "hooks.slack.com":
            return httpx.Response(seen.slack_status, text="ok")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("trd.notify.telegram._TRANSPORT", httpx.MockTransport(handler))
    return seen


def notifier(audience: str = CHANNEL, **kwargs) -> TelegramNotifier:
    env = {SLACK_MIRROR_ENV: WEBHOOK, **kwargs.pop("env", {})}
    return TelegramNotifier("123:TEST", "-100TEST", audience=audience, env=env, **kwargs)


def hosts(calls: list[tuple[str, dict]]) -> list[str]:
    return [host for host, _ in calls]


def test_a_channel_message_goes_to_telegram_then_slack(calls) -> None:
    notifier().send("filled BUY AAPL 1 @ 200")
    assert hosts(calls) == ["api.telegram.org", "hooks.slack.com"]
    assert "filled BUY AAPL 1 @ 200" in calls[1][1]["text"]


def test_html_reaches_slack_as_mrkdwn(calls) -> None:
    notifier().send("<b>Daily report</b>\nup &amp; away", html=True)
    slack = calls[1][1]
    assert slack["mrkdwn"] is True
    assert "*Daily report*" in slack["text"]
    assert "<b>" not in slack["text"]


def test_a_private_message_is_never_mirrored(calls) -> None:
    notifier(PRIVATE).send("approve BUY AAPL in your broker app")
    assert hosts(calls) == ["api.telegram.org"]


def test_a_bot_reply_is_never_mirrored(calls) -> None:
    notifier(routed=False).send("added AAPL")
    assert hosts(calls) == ["api.telegram.org"]


def test_no_webhook_no_mirror(calls) -> None:
    TelegramNotifier("123:TEST", "-100TEST", env={}).send("hello")
    assert hosts(calls) == ["api.telegram.org"]


def test_a_routing_file_turns_the_mirror_off(calls) -> None:
    n = notifier(env={"TRD_NOTIFY_CONFIG": "/nonexistent.toml"})
    assert n.slack_webhook == ""


def test_a_slack_failure_never_fails_the_send(calls, caplog) -> None:
    calls.slack_status = 500
    with caplog.at_level(logging.WARNING, logger="trd.notify.telegram"):
        notifier().send("filled SELL AAPL 1 @ 210")
    assert hosts(calls)[0] == "api.telegram.org"
    assert "hooks.slack.com" in hosts(calls)
    assert "Slack mirror failed" in caplog.text
    assert WEBHOOK not in caplog.text


def test_a_bad_webhook_is_logged_not_raised(calls, caplog) -> None:
    n = notifier(env={SLACK_MIRROR_ENV: "https://example.com/hook"})
    with caplog.at_level(logging.WARNING, logger="trd.notify.telegram"):
        n.send("hello")
    assert hosts(calls) == ["api.telegram.org"]
    assert "Slack mirror failed" in caplog.text


def test_the_privacy_guard_runs_before_either(calls, monkeypatch) -> None:
    from trd.errors import NotifyError

    def refuse(text: str) -> None:
        raise NotifyError("refused")

    monkeypatch.setattr("trd.notify.telegram.guard", refuse)
    with pytest.raises(NotifyError):
        notifier().send("anything")
    assert calls == []
