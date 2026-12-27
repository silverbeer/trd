"""A Telegram bot that drives the engines from chat.

The engine already pushes fills to a channel. This makes the channel two-way:
"add PLTR to the day and swing engines" becomes a message rather than an ssh
session.

Three things decide the shape of this module.

**Long polling, not a webhook.** A webhook needs a public HTTPS endpoint with a
valid certificate. The engines run on a mini behind NAT, so the bot goes and
fetches instead: `getUpdates` holds the connection open for a few seconds and
returns whatever arrived. Outbound 443, same host the notifier already talks to.

**The bot never opens DuckDB.** It is resident; the scan CronJob is not. A
writer held open by a chat feature would lock out a scan, which puts Telegram in
the trading path. So reads answer from the files the scan entrypoint already
publishes, and writes are queued as intents for the next scan to apply. There is
still exactly one writer, and it is still the engine.

**One database is one engine.** `EngineConfigRepo.get()` takes the most recent
config, so the day engine and the swing engine are separate TRD_HOME directories
with separate CronJobs. A command naming both writes two queue files, one under
each engine's home, and each engine drains only its own.
"""

from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from sb_notify import Dispatcher, Press, receive_telegram

from trd.errors import NotifyError, ProviderError, SymbolNotFoundError, TrdError
from trd.models import InstrumentInfo
from trd.models.engine import ShortName, describe_short
from trd.notify.privacy import guard, redact_firms
from trd.notify.telegram import WORKING, PressAnswers, react
from trd.services.commands import QUEUE_DIR, CommandKind, enqueue
from trd.timeframes import SESSION_MINUTES, SESSION_OPEN_MINUTE

API_ROOT = "https://api.telegram.org"

# Telegram rejects anything longer outright; chunking beats a dropped reply.
MAX_MESSAGE = 4096

# How long Telegram holds an empty getUpdates open. Long enough that idling costs
# ~2 requests a minute, short enough that a rolling restart is not left hanging.
POLL_TIMEOUT = 25

# A symbol, not free text: what reaches the queue becomes a provider lookup and a
# watchlist row. Letters, digits, dot and dash — enough for BRK.B and BTC-USD.
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


class BotConfigError(TrdError):
    """The bot cannot start — a missing token, or no engines to talk to."""


@dataclass(frozen=True)
class EngineTarget:
    """One engine the bot can drive: a name to type in chat, and its TRD_HOME."""

    name: str
    home: Path


@dataclass(frozen=True)
class Reply:
    """What to say back. `chunks` because Telegram caps a message at 4096."""

    text: str

    def chunks(self) -> list[str]:
        return [self.text[i : i + MAX_MESSAGE] for i in range(0, len(self.text), MAX_MESSAGE)] or [
            ""
        ]


class Transport(Protocol):
    """The Telegram Bot API, narrowed to the two calls this needs.

    Same reasoning as MarketDataProvider: one small interface, a real
    implementation over urllib, and a fake in the tests so the suite never
    touches the network.
    """

    def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]: ...

    def send(self, chat_id: str, text: str) -> None: ...

    def set_commands(self, commands: list[tuple[str, str]]) -> None: ...

    # Buttons and reactions (SB-2326). The first two answer a press and may
    # raise sb-notify's DeliveryError, which receive_telegram logs; react
    # raises NotifyError.

    def answer_press(self, press_ref: str, text: str | None = None) -> None: ...

    def settle_buttons(self, chat_id: str, message_ref: str, label: str) -> None: ...

    def react(self, chat_id: str, message_id: int, emoji: str | None) -> None: ...


def _log(message: str) -> None:
    """Operator-facing diagnostics, straight to stdout.

    Not the reply channel and not Rich: this package must stay importable
    without a terminal, and the image runs unbuffered so `kubectl logs` sees
    each line as it happens. Never pass a URL here — the token is in it.
    """
    print(message, flush=True)


class TelegramTransport:
    """Bot API over stdlib urllib — same dependency-free choice as the notifier."""

    def __init__(self, token: str, api_root: str = API_ROOT) -> None:
        self.token = token
        self.api_root = api_root

    def _call(self, method: str, payload: dict[str, Any], timeout: int) -> Any:
        request = urllib.request.Request(
            f"{self.api_root}/bot{self.token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            # 409 is the one worth naming: two pollers on one token, which is a
            # deployment mistake (replicas > 1, or a RollingUpdate overlap) and
            # not a transient failure. The token is in the URL — never log exc.url.
            if exc.code == 409:
                raise NotifyError(
                    "Telegram 409 Conflict: another process is polling this bot token. "
                    "Only one poller may run (check replicas and the update strategy)."
                ) from None
            raise NotifyError(f"Telegram rejected {method} (HTTP {exc.code}).") from None
        except urllib.error.URLError as exc:
            raise NotifyError(f"Could not reach Telegram: {exc.reason}") from None
        if not body.get("ok"):
            raise NotifyError(f"Telegram refused {method}: {body.get('description', 'unknown')}")
        return body.get("result")

    def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            # Messages and button presses (SB-2326). Edits and channel posts
            # are dropped by Telegram before they reach us rather than being
            # parsed and ignored.
            "allowed_updates": ["message", "callback_query"],
        }
        if offset:
            payload["offset"] = offset
        # Socket timeout must outlast the long poll or every idle poll raises.
        result = self._call("getUpdates", payload, timeout=timeout + 10)
        return list(result or [])

    def send(self, chat_id: str, text: str) -> None:
        # No parse_mode, for the reason TelegramNotifier documents: reasons carry
        # %, parentheses and em-dashes, and legacy Markdown rejects the whole
        # message on one unmatched character. Guarded like TelegramNotifier.send:
        # a reply never says where money is held either (SB-1421).
        text = redact_firms(text)
        guard(text)
        self._call(
            "sendMessage",
            {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=15,
        )

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._call(
            "setMyCommands",
            {"commands": [{"command": c, "description": d} for c, d in commands]},
            timeout=15,
        )

    def answer_press(self, press_ref: str, text: str | None = None) -> None:
        PressAnswers(self.token).answer_press(press_ref, text)

    def settle_buttons(self, chat_id: str, message_ref: str, label: str) -> None:
        PressAnswers(self.token).settle_buttons(chat_id, message_ref, label)

    def react(self, chat_id: str, message_id: int, emoji: str | None) -> None:
        react(self.token, chat_id, message_id, emoji)


# --------------------------------------------------------------- parsing

MENU = [
    ("add", "Add a symbol to one or more engine universes"),
    ("rm", "Remove a symbol from one or more engine universes"),
    ("status", "Build, capacity, bar depth, P&L, money at risk"),
    ("book", "The open book and the strategy scorecard"),
    ("report", "Per-strategy expectancy over closed trades"),
    ("engines", "Which engines this bot can drive"),
    ("live", "Live engine right now: ENGINE vs HUMAN, today's P&L"),
    ("record", "Wins vs losses on the live engine: today and since start"),
    ("dots", "Green dots: names whose dip just turned up, sized for a human slot"),
    ("buy", "Buy a name into a live HUMAN slot (you approve in your broker app)"),
    ("sell", "Sell a live HUMAN-slot position (you approve in your broker app)"),
    ("hot", "Hot-day target for HUMAN winners, percent above entry (0 = off)"),
    ("target", "Move one HUMAN position's profit target: /target SYM N (percent)"),
    ("run", "Let one HUMAN position run (no target): /run SYM, /run SYM off"),
    ("help", "This list"),
]

HELP = "\n".join(
    [
        "trd engine bot — commands",
        "",
        "/add SYM [engine ...]   queue a universe add (all engines if none named)",
        "/rm SYM [engine ...]    queue a universe removal",
        "/status [engine]        build, capacity, bar depth, P&L, risk",
        "/book [engine]          open positions + scorecard, as last published",
        "/report [engine]        per-strategy expectancy",
        "/engines                list the engines this bot drives",
        "",
        "Live engine (real money):",
        "/live                   right now: worth, today, 🤖 ENGINE and 🧑 HUMAN",
        "/record                 wins vs losses: engine, human, by hand",
        "/dots                   green dots: a dip in an uptrend turning up",
        "/buy SYM                buy SYM into a human slot",
        "/sell SYM               sell a human-slot position",
        "/hot N                  on a hot day, let human winners run to +N% (0 = off)",
        "/hot SYM N | SYM off    the same for one human position, or back to /hot N",
        "/target SYM N           move one human position's target to +N% over entry",
        "/run SYM | SYM off      let one human position run (no target or time exit)",
        "",
        "Writes are queued and applied by the next scan (<=5 min during the",
        "session). Reads answer from the last published snapshot, so they are",
        "as fresh as the last scan.",
        "",
        "/buy and /sell place nothing themselves: they write an order the live",
        "runner places, and your broker app's trade approval is the yes/no.",
        "They reach HUMAN slots only — the engine's own trades stay with the",
        "rules ('trd engine close' from a terminal overrides one).",
    ]
)

LIVE_SNAPSHOT = "live.json"
DOTS_SNAPSHOT = "dots.json"

# A /live snapshot older than this during the session is said to be stale: the
# live scan publishes every five minutes, so three missed passes is a problem.
LIVE_STALE_MINUTES = 15


@dataclass(frozen=True)
class Command:
    """A parsed, validated instruction. `engines` is always resolved to real
    targets — an unknown name is rejected at parse time, not at apply time."""

    kind: str
    engines: list[EngineTarget]
    symbol: str | None = None
    # A setting's new value (/hot N, SB-2193).
    value: str | None = None


class ParseError(TrdError):
    """The message was addressed to us but is not a command we can run."""


def parse(text: str, engines: list[EngineTarget]) -> Command:
    """Turn message text into a Command, or raise ParseError with what to type.

    Bare text (no leading slash) is accepted for the read commands so "status"
    works as well as "/status"; writes require the slash, because a symbol and a
    verb are easy to type by accident.
    """
    words = text.strip().split()
    if not words:
        raise ParseError("Empty message. Try /help.")

    # In a group Telegram appends @botname to commands. Harmless here, but strip
    # it so /status@trdbot is not a different command from /status.
    verb = words[0].split("@", 1)[0].lstrip("/").lower()
    rest = words[1:]

    if verb in ("help", "start"):
        return Command(kind="help", engines=[])
    if verb == "engines":
        return Command(kind="engines", engines=engines)

    if verb == "live":
        return Command(kind="live", engines=[])
    if verb == "record":
        return Command(kind="record", engines=[])
    if verb == "dots":
        return Command(kind="dots", engines=[])

    if verb in ("buy", "sell"):
        # Real money: the slash is required, so a stray "buy" in chat is not an
        # order, and exactly one symbol, so "/buy AMD NVDA" is not half-read.
        if not words[0].startswith("/"):
            raise ParseError(f"Orders need the slash: /{verb} SYM.")
        if len(rest) != 1:
            raise ParseError(f"/{verb} takes one symbol, e.g. /{verb} AMD")
        symbol = rest[0].upper()
        if not SYMBOL.match(symbol):
            raise ParseError(f"{rest[0]!r} does not look like a symbol.")
        return Command(
            kind=CommandKind.HUMAN_BUY if verb == "buy" else CommandKind.HUMAN_SELL,
            engines=[],
            symbol=symbol,
        )

    if verb == "hot":
        # Changes how real positions exit: the slash is required, as for orders.
        if not words[0].startswith("/"):
            raise ParseError("Settings need the slash: /hot N.")
        # /hot N = every human position; /hot SYM N = one (SB-2194), and
        # /hot SYM off returns that one to the sleeve's setting.
        usage = "/hot N, /hot SYM N or /hot SYM off — e.g. /hot 5, /hot NVDA 8"
        if len(rest) not in (1, 2):
            raise ParseError(f"Usage: {usage} (0 = off)")
        symbol = None
        if len(rest) == 2:
            symbol = rest[0].upper()
            if not SYMBOL.match(symbol):
                raise ParseError(f"{rest[0]!r} does not look like a symbol. {usage}")
        raw = rest[-1].rstrip("%")
        if symbol is not None and raw.lower() in ("off", "clear", "default"):
            return Command(
                kind=CommandKind.HUMAN_HOT_TARGET, engines=[], symbol=symbol, value="off"
            )
        try:
            pct = float(raw)
        except ValueError as exc:
            raise ParseError(f"{rest[-1]!r} is not a percent. {usage}") from exc
        if pct < 0:
            raise ParseError("/hot cannot be negative; 0 switches it off.")
        return Command(kind=CommandKind.HUMAN_HOT_TARGET, engines=[], symbol=symbol, value=raw)

    if verb in ("target", "run"):
        # Changes how a real position exits: the slash is required (SB-2196).
        usage = (
            "/target SYM N — e.g. /target NVDA 10"
            if verb == "target"
            else "/run SYM or /run SYM off"
        )
        if not words[0].startswith("/"):
            raise ParseError(f"Settings need the slash: {usage}.")
        if not rest or len(rest) > 2 or (verb == "target" and len(rest) != 2):
            raise ParseError(f"Usage: {usage}")
        symbol = rest[0].upper()
        if not SYMBOL.match(symbol):
            raise ParseError(f"{rest[0]!r} does not look like a symbol. {usage}")
        if verb == "run":
            flag = rest[1].lower() if len(rest) == 2 else "on"
            if flag not in ("on", "off"):
                raise ParseError(f"Usage: {usage}")
            return Command(kind=CommandKind.HUMAN_RUN, engines=[], symbol=symbol, value=flag)
        raw = rest[1].rstrip("%")
        try:
            pct = float(raw)
        except ValueError as exc:
            raise ParseError(f"{rest[1]!r} is not a percent. {usage}") from exc
        if pct <= 0:
            raise ParseError("/target must be above 0 — it is a percent over the entry.")
        return Command(kind=CommandKind.HUMAN_TARGET, engines=[], symbol=symbol, value=raw)

    if verb in ("status", "book", "positions", "report"):
        kind = "book" if verb == "positions" else verb
        return Command(kind=kind, engines=_targets(rest, engines))

    if verb in ("add", "rm", "remove"):
        if not rest:
            raise ParseError(f"/{verb} needs a symbol, e.g. /{verb} PLTR day swing")
        symbol = rest[0].upper()
        if not SYMBOL.match(symbol):
            raise ParseError(f"{rest[0]!r} does not look like a symbol.")
        return Command(
            kind=CommandKind.ADD if verb == "add" else CommandKind.REMOVE,
            engines=_targets(rest[1:], engines),
            symbol=symbol,
        )

    raise ParseError(f"Unknown command {words[0]!r}. Try /help.")


def _targets(names: list[str], engines: list[EngineTarget]) -> list[EngineTarget]:
    """Resolve engine names, defaulting to every engine.

    Defaulting to all is the right bias for this bot: the universes are meant to
    agree, and the common case really is "put this name in front of both sets of
    rules". Naming one is the exception, so it is the thing you have to type.
    """
    if not names:
        return list(engines)
    known = {e.name.lower(): e for e in engines}
    out: list[EngineTarget] = []
    for name in names:
        target = known.get(name.lower())
        if target is None:
            raise ParseError(
                f"Unknown engine {name!r}. Known: {', '.join(e.name for e in engines)}."
            )
        if target not in out:
            out.append(target)
    return out


# --------------------------------------------------------------- handling


def format_status(payload: dict[str, Any]) -> str:
    """A `trd engine status --json` document as a few lines worth reading on a
    phone. Realized / unrealized / net together, never the total alone."""
    universe = payload.get("universe") or []
    short = payload.get("short_history") or []
    lines = []
    # A halt goes first: a halted live engine otherwise reads as a quiet one,
    # positions and P&L looking perfectly normal while it places nothing.
    if payload.get("halted"):
        cause = payload.get("halted_by") or "hand"
        since = str(payload.get("halted_at") or "?")[:16].replace("T", " ")
        reason = payload.get("halt_reason") or "no reason given"
        lines.append(f"⛔ HALTED ({cause}, since {since}): {reason}")
        lines.append("   no buys written or placed — trd engine resume to lift it")
    if payload.get("mode") == "live":
        lines.append(
            f"💵 LIVE · open intents {payload.get('open_intents', 0)}"
            f" · awaiting approval {payload.get('awaiting_approval', 0)}"
            f" · settled cash {_cash(payload.get('cash_settled'))}"
        )
        if payload.get("stuck_intents"):
            lines.append(f"⚠ {payload['stuck_intents']} stuck intent(s) — trd engine intents")
    lines += [
        f"{payload.get('account', '?')} · {payload.get('timeframe', '?')} "
        f"· build {payload.get('build', '?')}",
        f"positions {payload.get('open_positions', 0)}/{payload.get('max_positions', 0)}"
        f" · universe {len(universe)}"
        f" · closed {payload.get('closed_trades', 0)}",
        f"realized {_money(payload.get('realized'))}"
        f" · unrealized {_money(payload.get('unrealized'))}"
        f" · NET {_money(payload.get('net_pnl'))}",
        f"committed {_money(payload.get('committed'))}"
        f" · at risk {_money(payload.get('risk_at_stop'))}",
        f"bars {payload.get('bars_total', 0)} through {payload.get('bars_last') or '—'}"
        f" · last scan {payload.get('last_scan') or 'never'}",
    ]
    detail = payload.get("short_detail")
    if detail:
        # Per rule (SB-1433): a name breakout trades while the 200-day rules wait
        # is warming up, not dead. Only one no rule clears is "not tradable yet".
        names = [ShortName.model_validate(row) for row in detail]
        dead = [n for n in names if not n.tradable]
        if dead:
            listed = ", ".join(f"{n.symbol}({n.bars})" for n in dead[:8])
            lines.append(f"⚠ below warm-up, not tradable yet: {listed}")
        lines += [f"⏳ {line}" for line in describe_short([n for n in names if n.tradable])]
    elif short:
        # A status.json published before SB-1433 carries bar counts only.
        listed = ", ".join(f"{row[0]}({row[1]})" for row in short[:8])
        lines.append(f"⚠ below warm-up: {listed}")
    if payload.get("config_refused"):
        lines.append("⚠ this config is one 'engine init' would refuse — see trd engine status")
    return "\n".join(lines)


def _money(value: Any) -> str:
    if value is None:
        return "—"
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{amount:+,.2f}"


def _cash(value: Any) -> str:
    """A balance, not a gain: no sign."""
    if value is None:
        return "—"
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return str(value)


def read_snapshot(home: Path, name: str) -> str | None:
    """A file the scan entrypoint published, or None if it never has.

    Reading is the whole point: these files exist so something can see the engine
    without opening its database.
    """
    path = home / name
    try:
        return path.read_text()
    except OSError:
        return None


def _closed_by_hand(home: Path, rows: list[dict[str, Any]]) -> int:
    """Closed trades the published scorecard leaves out: manual closes (`trd
    engine close`). status.json counts every closed trade and report.json only
    the strategies' own, so the difference is the ones closed by hand."""
    raw = read_snapshot(home, "status.json")
    try:
        closed = int(json.loads(raw).get("closed_trades") or 0) if raw else 0
    except (ValueError, AttributeError, TypeError):
        return 0
    scored = sum(int(row.get("trades") or 0) for row in rows)
    return max(closed - scored, 0)


def _by_hand_line(count: int) -> str:
    return f"{count} trade(s) closed by hand — excluded from the scorecard"


def _in_session(moment: datetime) -> bool:
    """A weekday clock, not a market calendar (see `_when_applied`)."""
    minute = moment.hour * 60 + moment.minute
    return (
        moment.weekday() < 5
        and SESSION_OPEN_MINUTE <= minute < SESSION_OPEN_MINUTE + SESSION_MINUTES
    )


def _when_applied(now: datetime | None = None) -> str:
    """When the queue will actually be drained, in words that are true.

    The reply used to say "applies on the next scan (<=5 min during the
    session)" at every hour of the day, which is false for anything typed in the
    evening — the four commands that prompted this were all sent outside a
    session, and one of them waited sixteen hours.

    A weekday clock, not a market calendar: this engine has never had one, and a
    holiday makes the estimate optimistic rather than wrong in a way that
    matters.
    """
    moment = now or datetime.now()
    if _in_session(moment):
        return "applies on the next scan (<=5 min)"
    return "applies at the next session open (09:30 ET)"


class CommandBot:
    """Poll, authorize, act, reply. Owns no database and no market data."""

    def __init__(
        self,
        transport: Transport,
        engines: list[EngineTarget],
        allowed_user_ids: set[int],
        state_dir: Path,
        verify_symbol: Callable[[str], InstrumentInfo] | None = None,
    ) -> None:
        if not engines:
            raise BotConfigError(
                "No engines configured. Set TRD_BOT_ENGINES, e.g. "
                "'swing=/engines/swing,day=/engines/day'."
            )
        if not allowed_user_ids:
            raise BotConfigError(
                "No authorized users. Set TRD_BOT_ALLOWED_USER_IDS to your numeric "
                "Telegram user id — an unrestricted bot would take commands from anyone."
            )
        # Two names for one directory is never a valid configuration, and from
        # inside the bot it is indistinguishable from a correct one: both homes
        # read "ok" and every command appears to work. What it actually does is
        # lose writes. A two-engine /add queues one file per home named by
        # update_id, so with both homes the same path the second write overwrites
        # the first under an identical filename and one engine silently never
        # gets the command. Shipped exactly that way on 2026-08-21, via a sed
        # bug in the deploy script that mounted both volumes on ~/.trd-day.
        #
        # Resolved, so /a and /a/../a are recognised as one home.
        by_path: dict[Path, list[str]] = {}
        for engine in engines:
            by_path.setdefault(engine.home.resolve(), []).append(engine.name)
        clashes = {path: names for path, names in by_path.items() if len(names) > 1}
        if clashes:
            detail = "; ".join(
                f"{' and '.join(names)} both use {path}" for path, names in clashes.items()
            )
            raise BotConfigError(
                f"Two engines share one home: {detail}. Each engine is a separate "
                "database and a separate queue directory — sharing one loses commands "
                "rather than failing. Check TRD_BOT_ENGINES and the mounted volumes."
            )
        self.transport = transport
        self.engines = engines
        self.allowed_user_ids = allowed_user_ids
        self.state_dir = state_dir
        self.offset_path = state_dir / ".telegram-offset"
        # Injected rather than constructed here: the bot must stay buildable
        # without a market-data provider — the tests run offline, and this is the
        # one place it touches anything but Telegram and the queue directories.
        self.verify_symbol = verify_symbol
        # Set by handle() for the update in hand: a queue file is named by its
        # update_id, and remembers the message to mark 👍 once applied.
        self._update_id = 0
        self._message_id: int | None = None
        self._queued = False
        self.dispatcher = self._presses()

    # ------------------------------------------------------------ offset

    def offset(self) -> int:
        """The last acked update_id + 1, persisted across restarts.

        Telegram redelivers anything unacked for 24h. Without this file a pod
        restart replays a day of commands — the queue's update_id keying makes
        that harmless, but a chat full of duplicate confirmations is its own bug.
        """
        try:
            return int(self.offset_path.read_text().strip())
        except (OSError, ValueError):
            return 0

    def _remember(self, offset: int) -> None:
        tmp = self.offset_path.with_suffix(".tmp")
        tmp.write_text(str(offset))
        tmp.replace(self.offset_path)

    # ------------------------------------------------------------- loop

    def poll_once(self, timeout: int = POLL_TIMEOUT) -> int:
        """One getUpdates round trip. Returns how many updates were handled."""
        updates = self.transport.get_updates(offset=self.offset(), timeout=timeout)
        handled = 0
        for update in updates:
            try:
                self.handle(update)
            finally:
                # Ack even on failure. A message that crashes the handler would
                # otherwise be redelivered forever and the bot would never move
                # past it — a poison pill that takes the whole channel down.
                self._remember(int(update["update_id"]) + 1)
            handled += 1
        return handled

    def serve(self, passes: int | None = None, timeout: int = POLL_TIMEOUT) -> None:
        """Poll until stopped. `passes` bounds it for tests and smoke runs."""
        self.transport.set_commands(MENU)
        done = 0
        while passes is None or done < passes:
            try:
                self.poll_once(timeout=timeout)
            except NotifyError as exc:
                if "409" in str(exc):
                    # A second poller is a deployment fault, not weather. Crash so
                    # the pod restarts visibly rather than looping in silence.
                    raise
                time.sleep(5)
            done += 1

    # ---------------------------------------------------------- handling

    def handle(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            # A button press (SB-2326). receive_telegram checks the user
            # against the same allowlist before any handler runs.
            self._update_id = int(update["update_id"])
            self._message_id = None
            self._queued = False
            receive_telegram(update, self.dispatcher, self.transport)
            return
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        text = message.get("text") or ""

        # Authorization, in this order and before anything else touches `text`.
        #
        # The numeric user id, never the username: usernames are user-changeable
        # and, once released, re-registerable by somebody else. `chat.type` must
        # be private — a channel post carries no reliable sender, so there would
        # be nobody to authorize, and the fills channel must stay one-way.
        raw_id = sender.get("id")
        if raw_id is None:
            return
        try:
            user_id = int(raw_id)
        except (TypeError, ValueError):
            return
        known = user_id in self.allowed_user_ids
        if chat.get("type") != "private":
            # Still dropped: a group post has no reliable sender to authorize and
            # the alert channel stays one-way. But when the sender is on the
            # allowlist there is nobody to leak to, and this is the single most
            # likely first-use mistake — it looks exactly like a dead bot.
            if known:
                _log(
                    f"ignored a {chat.get('type')} message from an authorized user: "
                    "commands are only taken in the private chat"
                )
            return
        if not known:
            # Silently. A refusal tells a scanner the bot is live and worth
            # working on; silence is indistinguishable from a dead token — and
            # logging it would let anyone who found the bot fill the log.
            return
        if not text.strip():
            return

        chat_id = str(chat.get("id"))
        try:
            command = parse(text, self.engines)
        except ParseError as exc:
            self._reply(chat_id, str(exc))
            return

        self._update_id = int(update["update_id"])
        raw_message_id = message.get("message_id")
        self._message_id = int(raw_message_id) if raw_message_id is not None else None
        self._queued = False
        try:
            reply = self.run(command, update_id=self._update_id, user_id=user_id)
        except TrdError as exc:
            self._reply(chat_id, f"failed: {exc}")
            return
        self._reply(chat_id, reply.text)
        if self._queued and self._message_id is not None:
            # 👀 = queued, being worked on; the engine's drain sets 👍 when it
            # has applied it (SB-2326). A courtesy: never fails the command.
            try:
                self.transport.react(chat_id, self._message_id, WORKING)
            except NotifyError as exc:
                _log(f"reaction in chat {chat_id} failed: {exc}")

    def run(self, command: Command, update_id: int, user_id: int) -> Reply:
        if command.kind == "help":
            return Reply(HELP)
        if command.kind == "engines":
            return Reply(
                "engines this bot drives:\n"
                + "\n".join(f"  {e.name}  ({e.home})" for e in command.engines)
            )
        if command.kind == "status":
            return Reply(self._status(command.engines))
        if command.kind == "book":
            return Reply(self._published(command.engines, "status.txt"))
        if command.kind == "report":
            return Reply(self._report(command.engines))
        if command.kind == "live":
            return Reply(self._live())
        if command.kind == "record":
            return Reply(self._record())
        if command.kind == "dots":
            return Reply(self._dots())
        if command.kind in (CommandKind.HUMAN_BUY, CommandKind.HUMAN_SELL):
            live = self._live_engine()
            if live is None:
                return Reply("No live engine among this bot's engines — nothing queued.")
            command = Command(kind=command.kind, engines=[live], symbol=command.symbol)
        if command.kind == CommandKind.HUMAN_HOT_TARGET:
            live = self._live_engine()
            if live is None:
                return Reply("No live engine among this bot's engines — nothing queued.")
            self._enqueue(
                live.home,
                update_id=update_id,
                kind=command.kind,
                symbol=command.symbol or "",
                user_id=user_id,
                value=command.value,
            )
            what = (
                f"{command.symbol} back to the sleeve's"
                if command.value == "off"
                else f"{command.symbol + ' ' if command.symbol else ''}{command.value}%"
            )
            return Reply(
                f"queued: 🧑 hot-day target {what} → {live.name}\n"
                f"{_when_applied()}; you'll get a confirmation here."
            )
        if command.kind in (CommandKind.HUMAN_TARGET, CommandKind.HUMAN_RUN):
            live = self._live_engine()
            if live is None:
                return Reply("No live engine among this bot's engines — nothing queued.")
            self._enqueue(
                live.home,
                update_id=update_id,
                kind=command.kind,
                symbol=command.symbol or "",
                user_id=user_id,
                value=command.value,
            )
            what = (
                f"target {command.symbol} +{command.value}%"
                if command.kind == CommandKind.HUMAN_TARGET
                else f"let run {command.symbol} {command.value}"
            )
            return Reply(
                f"queued: 🧑 {what} → {live.name}\n"
                f"{_when_applied()}; you'll get a confirmation here."
            )
        return self._queue(command, update_id=update_id, user_id=user_id)

    def _enqueue(self, home: Path, **fields: Any) -> Path:
        """`enqueue`, remembering the message it came from (for the 👍)."""
        self._queued = True
        return enqueue(home, message_id=self._message_id, **fields)

    # ----------------------------------------------------------- buttons

    def _presses(self) -> Dispatcher:
        """What each button does (SB-2326). A press queues exactly what typing
        the command would; read buttons stay pressable (settle=False)."""
        dispatcher = Dispatcher()
        users = self.allowed_user_ids
        dispatcher.on("trd.run", self._press_run, allowed_users=users)
        dispatcher.on("trd.dots", self._press_show(self._dots), allowed_users=users, settle=False)
        dispatcher.on("trd.live", self._press_show(self._live), allowed_users=users, settle=False)
        return dispatcher

    def _press_run(self, press: Press) -> str:
        """[🏃 Let it run]: '/run SYM' from a button."""
        symbol = press.payload.upper()
        if not SYMBOL.match(symbol):
            raise ValueError(f"not a symbol: {press.payload!r}")
        reply = self.run(
            Command(kind=CommandKind.HUMAN_RUN, engines=[], symbol=symbol, value="on"),
            update_id=self._update_id,
            user_id=int(press.user_id),
        )
        if not self._queued:
            return reply.text
        return f"✅ queued: let {symbol} run"

    def _press_show(self, read: Callable[[], str]) -> Callable[[Press], str]:
        def show(press: Press) -> str:
            self._reply(press.chat_id or press.user_id, read())
            return "sent"

        return show

    # ------------------------------------------------------------ reads

    def _status(self, engines: list[EngineTarget]) -> str:
        blocks = []
        for engine in engines:
            raw = read_snapshot(engine.home, "status.json")
            if raw is None:
                blocks.append(f"[{engine.name}] no snapshot yet — has a scan run?")
                continue
            try:
                blocks.append(f"[{engine.name}]\n{format_status(json.loads(raw))}")
            except (ValueError, KeyError):
                blocks.append(f"[{engine.name}] snapshot unreadable")
        return "\n\n".join(blocks)

    def _report(self, engines: list[EngineTarget]) -> str:
        blocks = []
        for engine in engines:
            raw = read_snapshot(engine.home, "report.json")
            rows = json.loads(raw) if raw else []
            by_hand = _closed_by_hand(engine.home, rows)
            if not rows:
                blocks.append(
                    f"[{engine.name}] {_by_hand_line(by_hand)}"
                    if by_hand
                    else f"[{engine.name}] no closed trades yet"
                )
                continue
            lines = [f"[{engine.name}]"]
            for row in rows:
                # Expectancy before win rate, in that order on purpose: a rule can
                # win most of its trades and still lose money.
                expectancy = row.get("expectancy_r")
                win = row.get("win_rate")
                parts = [f"{row.get('trades', 0)} trades"]
                parts.append(
                    f"expectancy {float(expectancy):+.2f}R"
                    if expectancy is not None
                    else "no R yet"
                )
                if win is not None:
                    parts.append(f"{float(win):.0f}% win")
                lines.append(f"  {row.get('strategy', '?')}: {', '.join(parts)}")
            if by_hand:
                lines.append(f"  {_by_hand_line(by_hand)}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _live_engine(self) -> EngineTarget | None:
        """The engine whose published status says it trades real money. From
        the snapshot, not a name: a home is live because its config is, and the
        bot never opens the database to ask."""
        for engine in self.engines:
            raw = read_snapshot(engine.home, "status.json")
            if raw is None:
                continue
            try:
                if json.loads(raw).get("mode") == "live":
                    return engine
            except ValueError:
                continue
        return None

    def _live(self, now: datetime | None = None) -> str:
        engine = self._live_engine()
        if engine is None:
            return "No live engine among this bot's engines."
        raw = read_snapshot(engine.home, LIVE_SNAPSHOT)
        if raw is None:
            return f"[{engine.name}] no live snapshot yet — it is published by each live scan."
        try:
            payload = json.loads(raw)
            message = str(payload["message"])
            as_of = datetime.fromisoformat(payload["live"]["as_of"])
        except (ValueError, KeyError, TypeError):
            return f"[{engine.name}] live snapshot unreadable"
        moment = now or datetime.now()
        age = int((moment - as_of).total_seconds() // 60)
        if _in_session(moment) and age > LIVE_STALE_MINUTES:
            message = (
                f"⚠️ STALE: published {age} min ago — the live scan may not be running.\n" + message
            )
        elif age > 1:
            message += f"\n(published {age} min ago by the last live scan)"
        return message

    def _record(self) -> str:
        """/record (SB-2197): the W/L block each live scan publishes in live.json."""
        engine = self._live_engine()
        if engine is None:
            return "No live engine among this bot's engines."
        raw = read_snapshot(engine.home, LIVE_SNAPSHOT)
        if raw is None:
            return f"[{engine.name}] no live snapshot yet — it is published by each live scan."
        try:
            return str(json.loads(raw)["record"])
        except (ValueError, KeyError, TypeError):
            return (
                f"[{engine.name}] no record in the live snapshot yet — the next live "
                "scan publishes it."
            )

    def _dots(self) -> str:
        """/dots (SB-2302): the green dots each live scan publishes in dots.json."""
        engine = self._live_engine()
        if engine is None:
            return "No live engine among this bot's engines."
        raw = read_snapshot(engine.home, DOTS_SNAPSHOT)
        if raw is None:
            return f"[{engine.name}] no green dots published yet — each live scan writes them."
        try:
            message = str(json.loads(raw)["message"])
        except (ValueError, KeyError, TypeError):
            return f"[{engine.name}] green dots snapshot unreadable"
        # The snapshot carries the alert chat's HTML; replies go without
        # parse_mode, so the tags come off here.
        return html.unescape(re.sub(r"<[^>]+>", "", message))

    def _published(self, engines: list[EngineTarget], name: str) -> str:
        blocks = []
        for engine in engines:
            text = read_snapshot(engine.home, name)
            blocks.append(
                f"[{engine.name}]\n{text.strip()}"
                if text
                else f"[{engine.name}] nothing published yet — has a scan run?"
            )
        return "\n\n".join(blocks)

    # ----------------------------------------------------------- writes

    def _queue(self, command: Command, update_id: int, user_id: int) -> Reply:
        assert command.symbol is not None
        # Verify an add before writing anything. A typo used to be confirmed
        # ("queued: add FISERV") and corrected by the engine at the next scan —
        # 16 hours later, at 09:30 the following morning, long after the ticker
        # you meant left your head.
        #
        # Only `add`: dropping a delisted name is exactly when the provider will
        # not resolve it, and refusing there would trap the name in the universe.
        if (
            command.kind in (CommandKind.ADD, CommandKind.HUMAN_BUY)
            and self.verify_symbol is not None
        ):
            try:
                info = self.verify_symbol(command.symbol)
            except SymbolNotFoundError:
                return Reply(
                    f"{command.symbol} — no such symbol. Nothing queued; "
                    "check the ticker and try again."
                )
            except ProviderError as exc:
                # Could not ask, which is not the same as an answer of no. A
                # network blip must not block a legitimate add, so this queues
                # and says the check did not happen.
                _log(f"could not verify {command.symbol}: {exc}")
                info = None
            else:
                _log(f"verified {command.symbol} ({_describe(info)})")
        else:
            info = None
        name = _describe(info) if info is not None else ""
        if command.kind in (CommandKind.HUMAN_BUY, CommandKind.HUMAN_SELL):
            (engine,) = command.engines
            self._enqueue(
                engine.home,
                update_id=update_id,
                kind=command.kind,
                symbol=command.symbol,
                user_id=user_id,
                info=info,
            )
            verb = "BUY" if command.kind == CommandKind.HUMAN_BUY else "SELL"
            what = f"{command.symbol} ({name})" if name else command.symbol
            return Reply(
                f"queued: 🧑 HUMAN {verb} {what} → {engine.name}\n"
                "The live engine picks it up within 10 min and replies here with the "
                "size, stop and target (or why not). Then the runner places it and "
                "your broker app asks you to approve. Nothing trades without that."
            )
        written = []
        for engine in command.engines:
            self._enqueue(
                engine.home,
                update_id=update_id,
                kind=command.kind,
                symbol=command.symbol,
                user_id=user_id,
                # Resolved once here, so no engine's drain asks the provider
                # again (SB-1510).
                info=info,
            )
            written.append(engine.name)
        verb = "add" if command.kind == CommandKind.ADD else "remove"
        what = f"{command.symbol} ({name})" if name else command.symbol
        return Reply(
            f"queued: {verb} {what} → {', '.join(written)}\n"
            f"{_when_applied()}; you'll get a confirmation here."
        )

    def _reply(self, chat_id: str, text: str) -> None:
        for chunk in Reply(text).chunks():
            try:
                self.transport.send(chat_id, chunk)
            except NotifyError as exc:
                # A reply that will not send must not stop the bot: the command
                # itself already succeeded, and the queue is the durable record.
                # It must not vanish either — silence here is indistinguishable
                # from a message that never arrived, and that ambiguity cost a
                # full setup session to unpick.
                _log(f"reply to chat {chat_id} failed: {exc}")
                return


# ----------------------------------------------------------------- env


def engines_from_env(env: dict[str, str] | None = None) -> list[EngineTarget]:
    """Parse TRD_BOT_ENGINES='swing=/engines/swing,day=/engines/day'.

    Explicit rather than discovered: the bot mounts each engine's home read-write
    only so it can drop queue files there, and a bot that went looking for
    databases could find the real portfolio's.
    """
    source = env if env is not None else dict(os.environ)
    raw = source.get("TRD_BOT_ENGINES", "").strip()
    targets: list[EngineTarget] = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, sep, home = chunk.partition("=")
        if not sep or not name.strip() or not home.strip():
            raise BotConfigError(
                f"Bad TRD_BOT_ENGINES entry {chunk!r}. Expected 'name=/path/to/home'."
            )
        targets.append(EngineTarget(name=name.strip(), home=Path(home.strip())))
    return targets


def allowed_users_from_env(env: dict[str, str] | None = None) -> set[int]:
    source = env if env is not None else dict(os.environ)
    raw = source.get("TRD_BOT_ALLOWED_USER_IDS", "")
    out: set[int] = set()
    for chunk in raw.replace(",", " ").split():
        try:
            out.add(int(chunk))
        except ValueError:
            raise BotConfigError(
                f"TRD_BOT_ALLOWED_USER_IDS entry {chunk!r} is not a numeric Telegram user id. "
                "Usernames are not accepted: they are changeable and re-registerable."
            ) from None
    return out


def bot_from_env(env: dict[str, str] | None = None) -> CommandBot:
    source = env if env is not None else dict(os.environ)
    token = source.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise BotConfigError("TELEGRAM_BOT_TOKEN is not set.")
    engines = engines_from_env(source)
    if not engines:
        raise BotConfigError(
            "TRD_BOT_ENGINES is empty. Set it to 'name=/path,name=/path' — one entry "
            "per engine home, since one database is one engine."
        )
    # Defaults beside the first engine's queue rather than in the image: the
    # offset has to outlive the pod, and only the mounted homes do.
    state = Path(source.get("TRD_BOT_STATE", "").strip() or engines[0].home / QUEUE_DIR)
    state.mkdir(parents=True, exist_ok=True)
    return CommandBot(
        transport=TelegramTransport(token),
        engines=engines,
        allowed_user_ids=allowed_users_from_env(source),
        state_dir=state,
        verify_symbol=_yfinance_verifier(),
    )


def _describe(info: InstrumentInfo) -> str:
    """Name and what kind of company it is, so the reply to /add answers "what
    did I just add" as well as "did it resolve"."""
    return " · ".join(p for p in (info.name or info.symbol, info.category) if p)


def _yfinance_verifier() -> Callable[[str], InstrumentInfo]:
    """Resolve a ticker to its name, for checking an add before queueing it.

    Imported here rather than at module scope so the bot module stays importable
    without the provider stack — this is the only thing in it that reaches
    anything other than Telegram and the queue directories. It still opens no
    database: that constraint is about DuckDB's single writer, not the network.
    """
    from trd.providers.yf import YFinanceProvider

    provider = YFinanceProvider()

    return provider.get_info
