"""The queue between the chat bot and the engine.

The bot is resident and the scan is not, and DuckDB has one writer. So the bot
never opens the database: it drops an intent here, and the next scan applies it.
That keeps the engine the only writer, and it costs one scan interval of latency
on a command whose effect — a name entering a universe — is measured in days.

The queue is a directory of small JSON files rather than a table, for the same
reason: a table would need a writer.

File naming carries two guarantees. The name is the zero-padded Telegram
`update_id`, which is monotonic, so sorting by filename replays commands in the
order they were typed. And applying moves the file into `done/` under the same
name, so a redelivered update (Telegram retains unacked ones for 24h) is
recognised and skipped rather than applied twice.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb
from pydantic import BaseModel

from trd.errors import NotTradableError, ProviderError, RateLimitedError, TrdError
from trd.models import Instrument, InstrumentInfo, InstrumentType, is_human
from trd.models.engine import OrderIntent
from trd.providers.base import MarketDataProvider
from trd.services.engine import EngineService
from trd.services.human import HumanService
from trd.services.sync import SyncService
from trd.services.watchlist import WatchlistService

QUEUE_DIR = "commands"
DONE_DIR = "done"

# Two years of daily bars behind a newly added name. The strategies need a couple
# of hundred bars before they will look at a symbol at all, so an add that only
# gap-fills the last week produces a universe member no rule can trade — which
# looks exactly like a rule that never fires.
BACKFILL_YEARS = 2

# How many passes a rate-limited command is kept for. Outside the session a pass
# is a ten-minute queue tick, so six is an hour of Yahoo telling us to wait —
# past that it is not a collision any more, and the command is reported failed.
MAX_RATE_LIMITED_ATTEMPTS = 6


class CommandKind:
    ADD = "add"
    REMOVE = "rm"
    # Live human slots from chat (SB-2105). Both write an order INTENT, never an
    # order: the live runner places it and the broker app's trade approval is
    # the yes/no. Only ever queued to a live engine's home.
    HUMAN_BUY = "human_buy"
    HUMAN_SELL = "human_sell"
    # The human sleeve's hot-day target (SB-2193): `value` is the percent, 0 = off.
    HUMAN_HOT_TARGET = "human_hot_target"
    # One human position's take-profit, any day (SB-2196): `value` is the percent.
    HUMAN_TARGET = "human_target"
    # Let one human position run (SB-2196): `value` "on" or "off".
    HUMAN_RUN = "human_run"


# A buy or sell typed in chat is a decision about the price seen when it was
# typed. One that sat in the queue longer than this (a drain failing, a cluster
# down) is refused rather than placed late: the owner may have changed their
# mind, and the market certainly moved. Same figure as the outbox's stale buy.
ORDER_COMMAND_MAX_AGE = timedelta(minutes=30)

TELEGRAM_SELL_REASON = "sold from Telegram"


class QueuedCommand(BaseModel):
    """One instruction, as written by the bot and read by the scan."""

    update_id: int
    kind: str
    symbol: str
    user_id: int
    queued_at: datetime
    # Passes this command was rate-limited on. Written back by the drain, never
    # by the bot.
    attempts: int = 0
    # The provider's profile of the symbol, resolved ONCE by the bot when it
    # verified the add (SB-1510). Without it every engine's drain asked Yahoo's
    # info endpoint — its most rate-limited — for the same name in the same
    # minute, and an ETF add gave up after six tries on three of four engines.
    info: InstrumentInfo | None = None
    # A setting's new value, as typed (SB-2193). Commands about a symbol leave it None.
    value: str | None = None
    # The chat message it was typed in, so the drain can mark it 👍 once
    # applied (SB-2326). None for a button press, and for older queue files.
    message_id: int | None = None


@dataclass(frozen=True)
class AppliedCommand:
    """What happened, in a sentence the bot can send back verbatim."""

    command: QueuedCommand
    ok: bool
    message: str
    # Rate-limited and left in the queue for the next pass. Only the first
    # deferral is worth a chat message; the later ones would be one every tick.
    deferred: bool = False

    @property
    def announce(self) -> bool:
        return not self.deferred or self.command.attempts == 0


def _queue_path(home: Path) -> Path:
    return home / QUEUE_DIR


def enqueue(
    home: Path,
    update_id: int,
    kind: str,
    symbol: str,
    user_id: int,
    now: datetime | None = None,
    info: InstrumentInfo | None = None,
    value: str | None = None,
    message_id: int | None = None,
) -> Path:
    """Write one intent for `home`'s engine to apply. Atomic: tmp then rename, so
    a scan reading the directory mid-write never sees a half-written file."""
    directory = _queue_path(home)
    directory.mkdir(parents=True, exist_ok=True)
    command = QueuedCommand(
        update_id=update_id,
        kind=kind,
        symbol=symbol.upper(),
        user_id=user_id,
        queued_at=now or datetime.now(),
        info=info,
        value=value,
        message_id=message_id,
    )
    path = directory / f"{update_id:020d}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(command.model_dump_json())
    tmp.replace(path)
    return path


def pending(home: Path) -> list[QueuedCommand]:
    """Queued commands in the order they were typed."""
    directory = _queue_path(home)
    if not directory.is_dir():
        return []
    out: list[QueuedCommand] = []
    for path in sorted(directory.glob("*.json")):
        try:
            out.append(QueuedCommand.model_validate_json(path.read_text()))
        except (OSError, ValueError):
            # An unparseable file is retired, not retried: leaving it would block
            # the queue behind it on every scan, forever.
            _retire(path)
    return out


def _retire(path: Path) -> None:
    done = path.parent / DONE_DIR
    done.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        path.replace(done / path.name)


def _rewrite(path: Path, command: QueuedCommand) -> None:
    """Write a command back under its own name — same tmp-then-rename as enqueue."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(command.model_dump_json())
    tmp.replace(path)


class CommandQueueService:
    """Applies queued chat commands. Runs inside the scan's process, which is the
    only thing holding the database open."""

    def __init__(self, conn: duckdb.DuckDBPyConnection, provider: MarketDataProvider) -> None:
        self.conn = conn
        self.provider = provider
        self.engine = EngineService(conn, provider)
        self.watchlists = WatchlistService(conn, provider)
        self.sync = SyncService(conn, provider)

    def drain(self, home: Path) -> list[AppliedCommand]:
        results: list[AppliedCommand] = []
        directory = _queue_path(home)
        for command in pending(home):
            path = directory / f"{command.update_id:020d}.json"
            if (directory / DONE_DIR / path.name).exists():
                # Already applied on an earlier pass and redelivered since.
                _retire(path)
                continue
            result = self.apply(command)
            results.append(result)
            if result.deferred:
                _rewrite(path, command.model_copy(update={"attempts": command.attempts + 1}))
            else:
                _retire(path)
        return results

    def apply(self, command: QueuedCommand, now: datetime | None = None) -> AppliedCommand:
        try:
            if command.kind == CommandKind.ADD:
                return AppliedCommand(command, True, self.add(command.symbol, command.info))
            if command.kind == CommandKind.REMOVE:
                return AppliedCommand(command, True, self.remove(command.symbol))
            if command.kind in (CommandKind.HUMAN_BUY, CommandKind.HUMAN_SELL):
                return AppliedCommand(command, True, self.human_order(command, now))
            if command.kind == CommandKind.HUMAN_HOT_TARGET:
                return AppliedCommand(command, True, self.hot_target(command, now))
            if command.kind == CommandKind.HUMAN_TARGET:
                return AppliedCommand(command, True, self.human_target(command))
            if command.kind == CommandKind.HUMAN_RUN:
                return AppliedCommand(command, True, self.human_run(command, now))
            return AppliedCommand(command, False, f"unknown command {command.kind!r}")
        except RateLimitedError as exc:
            # Yahoo's "come back later" is not an answer about the symbol. Four
            # engines drain in the same minute and ask about the same new name,
            # so one of them is routinely the request too many; retiring the
            # command there left that engine without the name for good.
            tries = command.attempts + 1
            if tries >= MAX_RATE_LIMITED_ATTEMPTS:
                return AppliedCommand(
                    command, False, f"{exc} — gave up after {tries} tries; send it again later."
                )
            return AppliedCommand(
                command,
                False,
                f"{command.symbol}: the data provider is rate limiting us. Still queued — "
                f"retrying on the next pass (up to {MAX_RATE_LIMITED_ATTEMPTS} tries).",
                deferred=True,
            )
        except TrdError as exc:
            return AppliedCommand(command, False, str(exc))

    # ------------------------------------------------------------- actions
    #
    # Public because `trd engine add` / `trd engine rm` call them directly. Chat
    # and terminal have to be the same code: two implementations of "add a name
    # to the universe" would drift, and the one that drifts is the one nobody
    # runs interactively.

    def add(self, symbol: str, info: InstrumentInfo | None = None) -> str:
        config = self.engine.config()
        # Before the watchlist write and before the backfill: an index that lands
        # in the universe is one a price-only rule can fire on. `pullback` and
        # `macd_cross` read no volume, so ^VIX — which has real OHLC and an 8%
        # daily range — would open a paper position in something with no shares,
        # stopped at 2 x the ATR of a mean-reverting index, and fold its
        # R-multiples into the scorecard beside real trades.
        instrument = self._profiled(symbol, info)
        if not instrument.tradable:
            raise NotTradableError(instrument.symbol)
        added = self.watchlists.add(symbol, config.watchlist)

        # Backfill before reporting. A name is only really in the universe once
        # it has the history its rules need, and saying "added" while the scan
        # silently skips it is worse than an error — the engine looks broken
        # rather than warming up.
        bars = self.sync.backfill_symbol(symbol, years=BACKFILL_YEARS)
        status = self.engine.status()
        short = {n.symbol: n for n in status.short_detail}
        name = short.get(symbol)
        where = f"{config.watchlist} ({status.account})"
        label = _label(instrument)
        prefix = f"added {label} to {where}" if added else f"{label} was already on {where}"
        if name is not None and not name.tradable:
            return (
                f"{prefix} — {name.bars} {status.bar_unit} bars, below what every "
                f"rule needs ({name.rules()}). Not tradable yet; "
                f"the daily sync will keep filling it in."
            )
        if name is not None:
            return (
                f"{prefix} — {name.bars} {status.bar_unit} bars: {name.rules()}. "
                f"The daily sync fills in the rest."
            )
        return f"{prefix} — {bars} bars pulled, ready to trade."

    def human_order(self, command: QueuedCommand, now: datetime | None = None) -> str:
        """A /buy or /sell typed in chat, applied as `trd engine human buy` or
        `trd engine close` would apply it — the same service calls, so chat and
        terminal cannot drift (SB-2105).

        /sell is for HUMAN slots only. A position the engine opened stays with
        the rules; closing one by hand is a terminal decision, not a tap.
        """
        moment = now or datetime.now()
        age = moment - command.queued_at
        if age > ORDER_COMMAND_MAX_AGE:
            verb = "buy" if command.kind == CommandKind.HUMAN_BUY else "sell"
            raise TrdError(
                f"/{verb} {command.symbol} waited {int(age.total_seconds() // 60)} min in the "
                "queue — too old to act on. Nothing placed; send it again if you still want it."
            )
        if command.kind == CommandKind.HUMAN_BUY:
            result = HumanService(self.conn, self.provider).buy(
                command.symbol, moment, note="bought from Telegram"
            )
            intent = result.intent.intent
            text = (
                f"🧑 HUMAN BUY {result.symbol} {intent.quantity.normalize():f} sh "
                f"(~${intent.notional:,.2f} @ ${intent.ref_price:,.2f}, a reference) — "
                f"intent #{intent.id}.\n"
                f"Plan: stop ${intent.stop_price:,.2f} · target ${intent.target_price:,.2f}; "
                "the engine runs the exit from the fill.\n"
                f"{_timing(intent)}"
            )
            return text + self._join_universe(result.symbol, command.info)

        config = self.engine.config()
        if not config.is_live:
            raise TrdError("/sell is for the live engine's human slots; this engine is paper.")
        account = self.engine.account()
        held = [
            p for p, i in self.engine.positions.list_open(account.id) if i.symbol == command.symbol
        ]
        if not held:
            raise TrdError(f"No open position in {command.symbol}. /live shows the book.")
        if not is_human(held[0].strategy):
            raise TrdError(
                f"{command.symbol} is an 🤖 ENGINE position ({held[0].strategy}), not a human "
                "slot — the rules manage its exit. To override them, run "
                f"'trd engine close {command.symbol}' from a terminal."
            )
        result = self.engine.close(command.symbol, reason=TELEGRAM_SELL_REASON, at=moment)
        if result.intent is None:
            raise TrdError(f"{command.symbol}: the close wrote no sell order.")
        intent = result.intent.intent
        verb = "adopted the pending exit" if result.adopted is not None else "queued"
        lines = [
            f"🧑 HUMAN SELL {result.symbol} {intent.quantity.normalize():f} sh "
            f"(~${intent.notional:,.2f} @ ${intent.ref_price:,.2f}, a reference) — "
            f"{verb}, intent #{intent.id}.",
            _timing(intent),
        ]
        if result.warning:
            lines.append(f"warning: {result.warning}")
        return "\n".join(lines)

    def hot_target(self, command: QueuedCommand, now: datetime | None = None) -> str:
        """/hot N from chat: the human sleeve's hot-day target, as
        'trd engine human set --hot-target-pct N' sets it (SB-2193)."""
        human = HumanService(self.conn, self.provider)
        moment = now or datetime.now()
        if command.symbol:
            # One position (SB-2194); "off" returns it to the sleeve's setting.
            pct_or_none = None
            if command.value != "off":
                try:
                    pct_or_none = Decimal(command.value or "")
                except ArithmeticError as exc:
                    raise TrdError(f"/hot takes a percent — not {command.value!r}.") from exc
            level = human.hot(command.symbol, moment, pct_or_none)
            if level is None or level <= 0:
                return (
                    f"🧑 {command.symbol}: hot-day target OFF — it sells at its own target, "
                    "hot day or not."
                )
            where = "the sleeve's setting" if pct_or_none is None else "this position only"
            return (
                f"🧑 {command.symbol}: on a hot day it runs to +{level.normalize():f}% above "
                f"its entry ({where}), from the next scan."
            )
        try:
            pct = Decimal(command.value or "")
        except ArithmeticError as exc:
            raise TrdError(f"/hot takes a percent, e.g. /hot 5 — not {command.value!r}.") from exc
        view = HumanService(self.conn, self.provider).set(now or datetime.now(), hot_target_pct=pct)
        level = view.sleeve.hot_target() if view.sleeve is not None else pct
        if level <= 0:
            return "🧑 hot-day target OFF: human winners sell at their own target, hot day or not."
        return (
            f"🧑 hot-day target +{level.normalize():f}%: on a hot day a human winner runs "
            "past its own target and sells at this many percent above its entry. "
            "Open positions included, from the next scan."
        )

    def human_target(self, command: QueuedCommand) -> str:
        """/target SYM N from chat: 'trd engine human target SYM N' (SB-2196)."""
        try:
            pct = Decimal(command.value or "")
        except ArithmeticError as exc:
            raise TrdError(
                f"/target takes a percent, e.g. /target NVDA 10 — not {command.value!r}."
            ) from exc
        moved = HumanService(self.conn, self.provider).target(command.symbol, pct)
        line = (
            f"🧑 {moved.symbol}: target {moved.old_target:.2f} → {moved.target_price:.2f} "
            f"(+{moved.pct.normalize():f}% over the {moved.entry_price:.2f} entry), "
            "from the next scan."
        )
        if moved.let_run:
            line += (
                f" It is set to let run, which skips targets: /run {moved.symbol} off to use it."
            )
        return line

    def human_run(self, command: QueuedCommand, now: datetime | None = None) -> str:
        """/run SYM [off] from chat: 'trd engine human run SYM [--off]' (SB-2196)."""
        on = command.value != "off"
        HumanService(self.conn, self.provider).let_run(command.symbol, now or datetime.now(), on)
        if on:
            return (
                f"🧑 {command.symbol}: LET RUN — no target or time exit from the next scan; "
                "the stop, trail and indicator exit still apply. A sell already waiting in "
                f"your broker app is not withdrawn: decline it there. /run {command.symbol} "
                "off to go back."
            )
        return f"🧑 {command.symbol}: let-run OFF — its target and time exit apply again."

    def _join_universe(self, symbol: str, info: InstrumentInfo | None) -> str:
        """A name bought from chat joins the live universe (SB-2105), so the
        syncs keep its bars and earnings dates current like every other name.

        After the buy, never before: a refused buy must leave the universe as it
        was. And never fatal: the order intent is already written, and an add
        that fails must not read as a buy that failed.
        """
        if symbol in {i.symbol for i in self.engine.universe()}:
            return ""
        try:
            added = self.add(symbol, info)
        except TrdError as exc:
            return f"\nNot added to the universe: {exc}. '/add {symbol}' retries."
        return f"\nUniverse: {added}. Once you sell it, the engine's own rules may trade it."

    def _profiled(self, symbol: str, info: InstrumentInfo | None = None) -> Instrument:
        """The instrument, created or re-profiled from the provider as needed.

        A name added again is the moment to repair a thin profile: the row was
        written on whatever day it was first seen, and Yahoo's info call comes
        back without sector or industry often enough that a blank stored once
        would otherwise stay blank. Best effort only — the add is about the
        universe, and a provider error must not refuse it.

        `info` is the profile the bot already resolved; with it, no provider
        call is made at all. Only a stock is repaired: an ETF or a coin never
        has a sector, so "thin" there is the complete answer, and treating it
        as a gap re-asked Yahoo on every add (SB-1510).
        """
        repo = self.watchlists.instruments
        instrument = repo.get_by_symbol(symbol)
        if instrument is None:
            return repo.insert(info or self.provider.get_info(symbol))
        if (
            instrument.type != InstrumentType.STOCK
            or not instrument.tradable
            or (instrument.sector and instrument.industry)
        ):
            return instrument
        if info is not None:
            return repo.enrich(symbol, info) or instrument
        try:
            return repo.enrich(symbol, self.provider.get_info(symbol)) or instrument
        except ProviderError:
            return instrument

    def remove(self, symbol: str, closing: bool = False) -> str:
        """`closing`: the caller has just queued a live manual close of this name
        (`trd engine close --rm`), so the position ends with that sell, not with
        the rules."""
        config = self.engine.config()
        # Deliberately does not touch an open position. Dropping a name from the
        # universe stops new entries; the trade already on keeps its stop, its
        # target and its exit rules, and closes on the rules that opened it.
        # Straight from the repo rather than position_rows(): that would fetch
        # quotes to mark the book, and a removal has no use for a live price.
        account = self.engine.account()
        held = {i.symbol for _, i in self.engine.positions.list_open(account.id)}
        self.watchlists.remove(symbol, config.watchlist)
        note = f"removed {symbol} from {config.watchlist}"
        if symbol in held:
            if closing:
                return f"{note} — the open position closes when the manual sell fills."
            return f"{note} — the open position stays and will close on its own exit rules."
        return note


def _timing(intent: OrderIntent) -> str:
    """When the runner places it and when it lapses, without the terminal markup."""
    if intent.limit_price is not None:
        return (
            f"After hours: a whole-share LIMIT order at ${intent.limit_price:,.2f}. The live "
            "runner places it on its next pass, then approve it in your broker app. "
            f"Unfilled by {intent.lapses_at:%H:%M} ET it lapses."
        )
    if intent.not_before is not None:
        return (
            f"Queued for the open: placed {intent.not_before:%a %H:%M} ET as a market order — "
            f"approve it in your broker app then. Lapses {intent.lapses_at:%H:%M} ET."
        )
    return (
        "The live runner places it on its next pass (<=10 min), then approve it in your "
        f"broker app. Expires {intent.lapses_at:%H:%M} ET."
    )


def _label(instrument: Instrument) -> str:
    """'VRT (Vertiv Holdings Co · Industrials / Electrical Equipment & Parts)'."""
    detail = " · ".join(p for p in (instrument.name, instrument.category) if p)
    return f"{instrument.symbol} ({detail})" if detail else instrument.symbol
