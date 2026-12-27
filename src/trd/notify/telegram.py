"""trd's outbound messages, sent through sb-notify (SB-2324).

trd writes every message itself (plain text, or Telegram HTML for the few built
to escape every piece of data they carry) and hands it to sb-notify whole, as a
pre-rendered message: sb-notify owns the platforms, trd owns the words.

Two ways out, decided per send:

- DIRECT (the default): the message goes to this notifier's Telegram chat
  through sb-notify's Telegram sink, with trd's own bot token. Exactly the
  chats and words trd always used.
- ROUTED: with ``TRD_NOTIFY_CONFIG`` naming an sb-notify routing file, the
  message is an sb-notify event — ``source`` "trd", a ``kind`` per message type
  (``trd.fill``, ``trd.live_report``, ...), tag ``audience`` = ``channel`` (the
  public feed) or ``private`` (the alert chat: calls to action on real money) —
  and that file's routes pick the destinations: Telegram, Slack, both. A
  private message must never be routed to a shared channel; the example config
  in deploy/notify.example.toml shows the split.

Either way the privacy guard runs first, in trd, before anything leaves.

SLACK MIRROR (SB-2327): with ``TRD_SLACK_CHANNEL_WEBHOOK`` set (a Slack
incoming webhook) and no routing file, every CHANNEL message sent direct is
also posted there, so the two apps can be compared side by side. A PRIVATE
message is never mirrored, and a Slack failure is logged, never raised:
Telegram stays the record.
"""

import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import replace

import httpx
from sb_notify import Action, Event, MessageFormat, NotifyStatus, notify
from sb_notify.markup import to_text
from sb_notify.sinks.base import (
    DeliveryError,
    InvalidDestinationError,
    NotificationConfigError,
)
from sb_notify.sinks.slack import SlackSink
from sb_notify.sinks.telegram import TelegramSink

from trd.errors import NotifyError
from trd.notify.privacy import guard, redact_firms

CONFIG_ENV = "TRD_NOTIFY_CONFIG"
SLACK_MIRROR_ENV = "TRD_SLACK_CHANNEL_WEBHOOK"
SOURCE = "trd"
CHANNEL = "channel"
PRIVATE = "private"
DEFAULT_KIND = "trd.message"
TITLE_MAX = 120

# What a live engine calls itself when nothing else is configured. Real money
# reads differently from paper at a glance, and the label is the first thing read.
LIVE_LABEL = "💵 live"

log = logging.getLogger(__name__)

# Tests swap this for an httpx.MockTransport: nothing here reaches the network.
_TRANSPORT: httpx.BaseTransport | None = None


def title_of(text: str, html: bool = False) -> str:
    """A message's first non-empty line, as plain text: the event's title (an
    email subject, a digest line, a log)."""
    plain = to_text(text) if html else text
    for line in plain.splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= TITLE_MAX else line[: TITLE_MAX - 1] + "…"
    return "trd"


class TelegramNotifier:
    """Sends trd's messages through sb-notify (see the module docstring).

    `audience` tags the message for routing (CHANNEL or PRIVATE); `kind` is
    the default message type, overridable per send. `routed=False` always
    sends direct — a bot reply to whoever typed a command goes back to them,
    whatever a routing file says.
    """

    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        audience: str = CHANNEL,
        kind: str = DEFAULT_KIND,
        routed: bool = True,
        env: dict[str, str] | None = None,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self.audience = audience
        self.kind = kind
        source = env if env is not None else dict(os.environ)
        self.config = source.get(CONFIG_ENV, "").strip() if routed else ""
        # Only a routed CHANNEL message is mirrored: a bot reply (routed=False)
        # never went to the channel, and a private one is a call to action on
        # real money that stays in the owner's chat.
        mirror = routed and not self.config
        self._webhook = source.get(SLACK_MIRROR_ENV, "").strip() if mirror else ""
        # What a send mirrors on its own: the channel's messages only.
        self.slack_webhook = self._webhook if audience == CHANNEL else ""

    def send(
        self,
        text: str,
        html: bool = False,
        kind: str | None = None,
        actions: Sequence[Action] = (),
        slack: bool = False,
    ) -> None:
        # Plain text by default: signal reasons carry %, em-dashes and
        # parentheses, and markup would reject the whole message on one
        # unmatched character. A dropped alert is worse than a missing bold.
        # `html` is for a message built to escape every piece of data it carries.
        # Every message passes here, so this is where one that would say where
        # money is held is refused (SB-1421) — before anything leaves the machine.
        text = redact_firms(text)
        guard(text)
        if actions and self.audience != PRIVATE:
            # A button acts on the engine (SB-2326): only the owner's private
            # chat may carry one, never a channel anybody else reads.
            raise ValueError("buttons go on private messages only")
        event = Event(
            source=SOURCE,
            title=title_of(text, html),
            kind=kind or self.kind,
            message=text,
            message_format=MessageFormat.HTML if html else MessageFormat.TEXT,
            tags={"audience": self.audience},
            actions=tuple(actions),
        )
        if self.config:
            self._route(event)
        else:
            self._direct(event)
            # `slack` mirrors a PRIVATE message too: only where the owner chose
            # it (the Sunday brief, SB-2329; Slack #trd is private to them).
            webhook = self._webhook if slack else self.slack_webhook
            if webhook:
                self._mirror(event, webhook)

    def _direct(self, event: Event) -> None:
        sink = TelegramSink(transport=_TRANSPORT, token=self.token)
        try:
            sink.send_event(self.chat_id, event)
        except (DeliveryError, NotificationConfigError) as exc:
            # sb-notify's errors name the platform and HTTP status, never the
            # URL — the token is in it.
            raise NotifyError(f"Telegram rejected the message ({exc}).") from None

    def _mirror(self, event: Event, webhook: str) -> None:
        """The same message to Slack. Best effort: Telegram already has it.
        Without its buttons: an incoming webhook draws them, but nothing on
        Slack answers a press yet."""
        sink = SlackSink(transport=_TRANSPORT)
        try:
            # A direct send skips the router's check that this is a Slack
            # webhook URL (the guard against posting anywhere else): run it here.
            sink.validate_destination(webhook)
            sink.send_event(webhook, replace(event, actions=()))
        except (DeliveryError, NotificationConfigError, InvalidDestinationError) as exc:
            # The error names the platform and status, never the webhook URL.
            log.warning("Slack mirror failed (%s); Telegram delivered.", exc)

    def _route(self, event: Event) -> None:
        result = notify(event, config=self.config, dedupe=False)
        if result.status in (NotifyStatus.DELIVERED, NotifyStatus.HELD, NotifyStatus.SUPPRESSED):
            return
        if result.status is NotifyStatus.UNROUTED:
            raise NotifyError(
                f"no route in {CONFIG_ENV} for kind {event.kind} "
                f"(audience {self.audience}): nothing sent."
            )
        failures = "; ".join(o.error or o.sink for o in result.outcomes if not o.delivered)
        raise NotifyError(f"sb-notify could not send: {result.error or failures}")


def label_from_env(
    exit_params: dict[str, float] | None = None,
    env: dict[str, str] | None = None,
    live: bool = False,
) -> str:
    """Which engine a pushed fill came from.

    `TRD_ENGINE_LABEL` wins — the k3s deploy sets it per CronJob, so two engines
    label themselves with their own names. Unset, it falls back to what the rule
    set already says about the engine: a `flat_at_minute` is what makes a day
    engine, and everything else carries overnight. That fallback means the label
    is right with no configuration at all, which matters because the failure mode
    is silent — an unlabelled fill still looks like a perfectly good message.
    A live engine falls back to LIVE_LABEL before either: that it trades real
    money matters more than how long it holds.
    """
    source = env if env is not None else dict(os.environ)
    explicit = source.get("TRD_ENGINE_LABEL", "").strip()
    if explicit:
        return explicit
    if live:
        return LIVE_LABEL
    return "day" if (exit_params or {}).get("flat_at_minute", 0) > 0 else "swing"


def from_env(
    env: dict[str, str] | None = None, kind: str = DEFAULT_KIND
) -> TelegramNotifier | None:
    """Build a notifier from TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.

    Returns None when unconfigured, so notification stays opt-in and a missing
    secret degrades to silence rather than an error.
    """
    source = env if env is not None else dict(os.environ)
    token = source.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = source.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return None
    return TelegramNotifier(token, chat_id, audience=CHANNEL, kind=kind, env=source)


# Why a live call to action was not sent. A message asking someone to approve a
# real-money order must reach that person, never the public feed by default.
ALERT_REFUSED = (
    "live alert NOT sent: neither TRD_LIVE_ALERT_CHAT_ID nor TRD_BOT_ALLOWED_USER_IDS "
    "is set, and a call to action on a real-money order is never posted to the "
    "public channel (TELEGRAM_CHAT_ID). Set one of them."
)


def alert_notifier_from_env(
    env: dict[str, str] | None = None,
    warn: Callable[[str], None] | None = None,
    channel_fallback: bool = False,
    error: Callable[[str], None] | None = None,
    kind: str = DEFAULT_KIND,
) -> TelegramNotifier | None:
    """A notifier for the live engine's ALERT chat: the messages that need a
    person to act — approve an order, look at a rejection, a halt.

    TRD_LIVE_ALERT_CHAT_ID, else the first id in TRD_BOT_ALLOWED_USER_IDS (a
    private chat with the bot has the user's own id). With neither, None — and
    `error` is told why: a live call to action does not fall back to the channel,
    where it would sit in a public feed among fills nobody has to act on.
    `channel_fallback` restores the old fallback to TELEGRAM_CHAT_ID (with `warn`
    told) for a caller whose messages are not calls to action on real money.
    Same bot token as `from_env`; None when there is none.
    """
    source = env if env is not None else dict(os.environ)
    token = source.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None
    chat_id = source.get("TRD_LIVE_ALERT_CHAT_ID", "").strip()
    if not chat_id:
        allowed = source.get("TRD_BOT_ALLOWED_USER_IDS", "").replace(",", " ").split()
        chat_id = allowed[0] if allowed else ""
    if not chat_id:
        if not channel_fallback:
            if error is not None:
                error(ALERT_REFUSED)
            return None
        chat_id = source.get("TELEGRAM_CHAT_ID", "").strip()
        if not chat_id:
            return None
        if warn is not None:
            warn(
                "TRD_LIVE_ALERT_CHAT_ID and TRD_BOT_ALLOWED_USER_IDS are not set — live "
                "alerts go to TELEGRAM_CHAT_ID, the channel."
            )
    return TelegramNotifier(token, chat_id, audience=PRIVATE, kind=kind, env=source)


# ------------------------------------------------- reactions and presses (SB-2326)

# Telegram allows only emoji from its own reaction list; these two are on it
# (✅ is not): https://core.telegram.org/bots/api#reactiontypeemoji
WORKING = "👀"
DONE = "👍"


def _sink(token: str) -> TelegramSink:
    return TelegramSink(transport=_TRANSPORT, token=token)


def react(token: str, chat_id: str, message_id: int | str, emoji: str | None) -> None:
    """Put `emoji` on a message in the owner's chat (None takes it off).

    Raises NotifyError; a caller treats a reaction as a courtesy and logs it.
    """
    try:
        _sink(token).react(str(chat_id), str(message_id), emoji)
    except (DeliveryError, NotificationConfigError) as exc:
        raise NotifyError(f"Telegram reaction failed ({exc}).") from None


class PressAnswers:
    """Answers a button press over sb-notify's Telegram sink: what
    `sb_notify.receive_telegram` needs (it catches DeliveryError itself)."""

    def __init__(self, token: str) -> None:
        self.token = token

    def answer_press(self, press_ref: str, text: str | None = None) -> None:
        _sink(self.token).answer_press(press_ref, text)

    def settle_buttons(self, chat_id: str, message_ref: str, label: str) -> None:
        _sink(self.token).settle_buttons(chat_id, message_ref, label)
