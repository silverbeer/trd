from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.conftest import FakeProvider
from trd.cli.app import app

runner = CliRunner()


def test_init_creates_db_and_account(cli_env: FakeProvider, tmp_path: Path) -> None:
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    assert "main" in result.output
    assert (tmp_path / "home" / "trd.duckdb").exists()


def test_buy_then_portfolio(cli_env: FakeProvider) -> None:
    assert runner.invoke(app, ["init"]).exit_code == 0
    result = runner.invoke(app, ["buy", "AAPL", "10", "--price", "150", "--date", "2026-01-05"])
    assert result.exit_code == 0, result.output
    assert "Bought 10 AAPL" in result.output

    result = runner.invoke(app, ["portfolio"])
    assert result.exit_code == 0, result.output
    assert "AAPL" in result.output
    assert "200.00" in result.output  # live fake quote
    shown = " ".join(result.output.split())
    assert "cost 1,500.00 → 2,000.00" in shown and "▲ +500.00" in shown  # the hero
    assert "Since bought" in shown and "Biggest" in shown

    result = runner.invoke(app, ["lots"])
    assert result.exit_code == 0, result.output
    shown = " ".join(result.output.split())
    assert "paid 1,500.00 → 2,000.00" in shown and "1 lots · 1 symbols" in shown
    assert "Best buys" in shown and "AAPL 2026-01-05" in shown


def test_sell_more_than_held_fails(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    runner.invoke(app, ["buy", "AAPL", "5", "--price", "150"])
    result = runner.invoke(app, ["sell", "AAPL", "10", "--price", "180"])
    assert result.exit_code == 1
    assert "only 5 held" in result.output


def test_quote_command(cli_env: FakeProvider) -> None:
    result = runner.invoke(app, ["quote", "btc-usd"])
    assert result.exit_code == 0, result.output
    assert "BTC-USD" in result.output
    assert "crypto" in result.output


def test_quote_unknown_symbol(cli_env: FakeProvider) -> None:
    result = runner.invoke(app, ["quote", "ZZZZZZ"])
    assert result.exit_code == 1


def test_import_command(cli_env: FakeProvider, tmp_path: Path) -> None:
    runner.invoke(app, ["init"])
    csv = tmp_path / "txns.csv"
    csv.write_text("date,account,symbol,side,quantity,price\n2026-01-05,main,NVDA,buy,3,100.00\n")
    result = runner.invoke(app, ["import", str(csv)])
    assert result.exit_code == 0, result.output
    assert "Imported 1" in result.output


def test_invalid_quantity_rejected(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["buy", "AAPL", "ten", "--price", "150"])
    assert result.exit_code == 1
    assert "invalid quantity" in result.output


def test_watch_add_ls_rm(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["watch", "add", "NVDA", "--list", "ai"])
    assert result.exit_code == 0, result.output
    assert "Watching NVDA" in result.output

    result = runner.invoke(app, ["watch", "ls", "ai"])
    assert result.exit_code == 0, result.output
    assert "NVDA" in result.output
    assert "120.00" in result.output

    result = runner.invoke(app, ["watch", "rm", "NVDA", "--list", "ai"])
    assert result.exit_code == 0, result.output

    result = runner.invoke(app, ["watch", "ls"])
    assert "Nothing watched" in result.output


def test_watch_rm_unknown_fails(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["watch", "rm", "NVDA"])
    assert result.exit_code == 1


def test_earnings_empty(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["earnings"])
    assert result.exit_code == 0, result.output
    assert "No earnings" in result.output


def test_account_add_and_ls(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["account", "add", "ira"])
    assert result.exit_code == 0, result.output
    assert "ira" in result.output

    result = runner.invoke(app, ["account", "add", "ira"])
    assert result.exit_code == 0
    assert "already exists" in result.output

    result = runner.invoke(app, ["account", "add", "paper", "--type", "simulation"])
    assert result.exit_code == 0, result.output

    result = runner.invoke(app, ["account", "ls"])
    assert result.exit_code == 0, result.output
    for name in ("main", "ira", "paper"):
        assert name in result.output

    result = runner.invoke(app, ["buy", "AAPL", "1", "--price", "100", "--account", "ira"])
    assert result.exit_code == 0, result.output


def test_account_add_bad_type(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["account", "add", "x", "--type", "margin"])
    assert result.exit_code == 1


def test_indicator_lifecycle(cli_env: FakeProvider) -> None:
    result = runner.invoke(app, ["init"])
    assert "Seeded" in result.output

    result = runner.invoke(app, ["indicator", "ls"])
    assert result.exit_code == 0, result.output
    assert "rsi" in result.output and "macd" in result.output

    result = runner.invoke(app, ["indicator", "catalog"])
    assert result.exit_code == 0
    assert "Bollinger" in result.output

    result = runner.invoke(
        app, ["indicator", "add", "ema", "--param", "period=8", "--note", "fast"]
    )
    assert result.exit_code == 0, result.output
    assert "ema" in result.output

    result = runner.invoke(app, ["indicator", "rm", "atr"])
    assert result.exit_code == 0, result.output

    result = runner.invoke(app, ["indicator", "info", "rsi"])
    assert result.exit_code == 0
    assert "overbought" in result.output.lower() or "Momentum" in result.output


def test_indicator_add_unknown_fails(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["indicator", "add", "vibes"])
    assert result.exit_code == 1


def test_indicators_panel(cli_env: FakeProvider) -> None:
    from datetime import date, timedelta
    from decimal import Decimal

    from trd.config import get_settings
    from trd.db.connection import connect
    from trd.models import DailyBar
    from trd.repos import InstrumentRepo, PriceRepo

    runner.invoke(app, ["init"])
    runner.invoke(app, ["watch", "add", "AAPL"])

    conn = connect(get_settings().db_path)
    instrument = InstrumentRepo(conn).get_by_symbol("AAPL")
    assert instrument is not None
    today = date.today()
    bars = [
        DailyBar(
            date=today - timedelta(days=300 - i),
            open=Decimal(100 + i),
            high=Decimal(102 + i),
            low=Decimal(99 + i),
            close=Decimal(101 + i),
            volume=1_000_000,
        )
        for i in range(300)
    ]
    PriceRepo(conn).upsert_daily(instrument.id, bars)
    conn.close()

    result = runner.invoke(app, ["indicators", "AAPL"])
    assert result.exit_code == 0, result.output
    assert "TREND" in result.output
    assert "overbought" in result.output  # rising series

    result = runner.invoke(app, ["indicators", "ZZZZ"])
    assert result.exit_code == 1


def test_sim_lifecycle(cli_env: FakeProvider) -> None:
    from trd.models import InstrumentType

    cli_env.add_symbol("SPY", price="500.00", prev_close="495.00", type_=InstrumentType.ETF)
    runner.invoke(app, ["init"])

    result = runner.invoke(app, ["sim", "init", "--monthly", "100"])
    assert result.exit_code == 0, result.output
    assert "100.00/month" in result.output

    result = runner.invoke(app, ["sim", "invest"])
    assert result.exit_code == 0, result.output
    assert "Recorded 0.2 SPY" in result.output

    result = runner.invoke(app, ["sim", "invest"])
    assert result.exit_code == 1  # same month

    result = runner.invoke(app, ["sim", "status"])
    assert result.exit_code == 0, result.output
    assert "Total invested" in result.output
    assert "100.00" in result.output


def test_sim_status_without_init(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["sim", "status"])
    assert result.exit_code == 1


def test_plan_on_real_account_lifecycle(cli_env: FakeProvider) -> None:
    from trd.models import InstrumentType

    cli_env.add_symbol("SPY", price="500.00", prev_close="495.00", type_=InstrumentType.ETF)
    cli_env.add_symbol("QQQ", price="200.00", type_=InstrumentType.ETF)
    runner.invoke(app, ["init"])
    runner.invoke(app, ["account", "add", "dca"])

    result = runner.invoke(
        app,
        [
            "plan",
            "set",
            "--account",
            "dca",
            "--monthly",
            "100",
            "--alloc",
            "SPY=30",
            "--alloc",
            "QQQ=70",
            "--note",
            "real monthly DCA",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "real money" in result.output

    result = runner.invoke(app, ["plan", "invest"])  # single plan: --account optional
    assert result.exit_code == 0, result.output
    assert "Recorded" in result.output
    assert "broker" in result.output  # real-account reminder

    result = runner.invoke(app, ["plan", "status", "--account", "dca"])
    assert result.exit_code == 0, result.output
    assert "Total invested" in result.output

    result = runner.invoke(app, ["plan", "ls"])
    assert result.exit_code == 0, result.output
    assert "dca" in result.output and "real" in result.output
    assert "DCA" in result.output  # goal column


def test_plan_set_unknown_account_fails(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["plan", "set", "--account", "nope"])
    assert result.exit_code == 1


def test_earnings_after_sync(cli_env: FakeProvider) -> None:
    from datetime import date, timedelta

    from trd.models import EarningsDate

    runner.invoke(app, ["init"])
    runner.invoke(app, ["watch", "add", "AAPL"])
    cli_env.earnings["AAPL"] = [EarningsDate(date=date.today() + timedelta(days=4))]
    result = runner.invoke(app, ["sync"])
    assert result.exit_code == 0, result.output
    assert "1 earnings dates" in result.output

    result = runner.invoke(app, ["earnings", "--days", "7"])
    assert result.exit_code == 0, result.output
    assert "AAPL" in result.output
    assert "4d" in result.output


def test_learn_list_and_term(cli_env: FakeProvider) -> None:
    result = runner.invoke(app, ["learn"])
    assert result.exit_code == 0, result.output
    assert "xirr" in result.output and "dca" in result.output

    result = runner.invoke(app, ["learn", "xirr"])
    assert result.exit_code == 0, result.output
    assert "Formula" in result.output
    assert "bisection" in result.output

    result = runner.invoke(app, ["learn", "moving"])
    assert result.exit_code == 0
    assert "Did you mean" in result.output

    result = runner.invoke(app, ["learn", "zzzzz"])
    assert result.exit_code == 1


def test_dca_alias_and_plan_alias(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    assert runner.invoke(app, ["dca", "ls"]).exit_code == 0
    assert runner.invoke(app, ["plan", "ls"]).exit_code == 0  # hidden back-compat alias


def test_dashboard_command(cli_env: FakeProvider) -> None:
    from datetime import date, datetime, timedelta
    from decimal import Decimal

    from trd.config import get_settings
    from trd.db.connection import connect
    from trd.models import InstrumentType, Side
    from trd.services import PortfolioService

    cli_env.add_symbol("SPY", price="100.00", prev_close="99.5", type_=InstrumentType.ETF)
    runner.invoke(app, ["init"])
    conn = connect(get_settings().db_path)
    portfolio = PortfolioService(conn, cli_env)
    old = datetime.combine(date.today() - timedelta(days=300), datetime.min.time())
    portfolio.record_trade("main", "AAPL", Side.BUY, Decimal(10), Decimal(150), executed_at=old)
    conn.close()

    result = runner.invoke(app, ["dashboard"])
    assert result.exit_code == 0, result.output
    assert "Portfolio value" in result.output
    assert "Total return" in result.output

    result = runner.invoke(app, ["dashboard", "--full"])
    assert result.exit_code == 0, result.output
    assert "Allocation" in result.output
    assert "Win rate" in result.output


def test_dashboard_empty(cli_env: FakeProvider) -> None:
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["dashboard"])
    assert result.exit_code == 0, result.output
    assert "No holdings" in result.output


def test_portfolio_sort_and_dust(cli_env: FakeProvider) -> None:
    from datetime import date, timedelta
    from decimal import Decimal

    from trd.config import get_settings
    from trd.db.connection import connect
    from trd.models import DailyBar, Side
    from trd.repos import InstrumentRepo, PriceRepo
    from trd.services import PortfolioService

    runner.invoke(app, ["init"])
    conn = connect(get_settings().db_path)
    pf = PortfolioService(conn, cli_env)
    # AAPL big (10@150 -> 2000 @200), NVDA dust (0.01@100 -> ~1.2)
    pf.record_trade("main", "AAPL", Side.BUY, Decimal(10), Decimal(150))
    pf.record_trade("main", "NVDA", Side.BUY, Decimal("0.01"), Decimal(100))
    # seed bars so sparklines render
    inst = InstrumentRepo(conn).get_by_symbol("AAPL")
    assert inst is not None
    today = date.today()
    PriceRepo(conn).upsert_daily(
        inst.id,
        [
            DailyBar(
                date=today - timedelta(days=30 - i),
                open=Decimal(100 + i),
                high=Decimal(100 + i),
                low=Decimal(100 + i),
                close=Decimal(100 + i),
                volume=1,
            )
            for i in range(30)
        ],
    )
    conn.close()

    result = runner.invoke(app, ["portfolio"])
    assert result.exit_code == 0, result.output
    assert "Wt" in result.output  # weight column
    assert "today" in result.output  # summary header

    # dust filter hides the tiny NVDA position
    result = runner.invoke(app, ["portfolio", "--min-value", "100"])
    assert result.exit_code == 0, result.output
    assert "smaller position" in result.output

    result = runner.invoke(app, ["portfolio", "--sort", "bogus"])
    assert result.exit_code == 1


def test_trend_change_pct_and_arrow() -> None:
    from trd.cli.render import trend_change

    up = trend_change([100, 130])  # +30%
    assert "green" in up and "↑30%" in up
    down = trend_change([100, 70])  # -30%
    assert "red" in down and "↓30%" in down
    assert trend_change([100, 100]) == "[dim]→0%[/dim]"  # flat
    assert trend_change([100.0]) == "—"  # too short


# --------------------------------------------------------------- json contract


def test_json_output_is_parseable_and_untruncated(cli_env: FakeProvider) -> None:
    """The reason --json exists: a Rich table at a narrow width silently replaces
    every number with an ellipsis, and nothing signals the loss."""
    import json

    assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["buy", "AAPL", "10", "--price", "150.123456"]).exit_code == 0

    result = runner.invoke(app, ["portfolio", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload[0]["instrument"]["symbol"] == "AAPL"
    # Full precision, as a number — not "150.12" and not a formatted string.
    assert float(payload[0]["quantity"]) == 10.0


def test_json_errors_are_json_with_a_nonzero_exit(cli_env: FakeProvider) -> None:
    """An agent hits failure paths constantly. A decorated human error on stdout
    turns every one into a parse failure instead of a handled state."""
    import json

    assert runner.invoke(app, ["init"]).exit_code == 0
    result = runner.invoke(app, ["engine", "report", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]
    assert "engine init" in payload["message"]
    # Compact, matching model_dump_json: every --json document has one shape
    # whether it succeeded or failed, so a shell grep works on both.
    assert '", "' not in result.output
    assert '"error":"' in result.output


def test_human_errors_stay_human(cli_env: FakeProvider) -> None:
    """Without --json nothing changes: no JSON leaks into a human's terminal."""
    assert runner.invoke(app, ["init"]).exit_code == 0
    result = runner.invoke(app, ["engine", "report"])
    assert result.exit_code == 1
    assert "error:" in result.output
    assert "{" not in result.output


def test_json_output_carries_no_ansi_or_wrapping(cli_env: FakeProvider) -> None:
    """console.print_json colours and re-wraps to terminal width; both corrupt a
    pipe, so machine output goes through plain print instead."""
    import json

    assert runner.invoke(app, ["init"]).exit_code == 0
    for symbol in ("AAPL", "NVDA", "BTC-USD"):
        runner.invoke(app, ["watch", "add", symbol])

    result = runner.invoke(app, ["watch", "ls", "--json"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.output  # no ANSI escapes
    assert len(result.output.strip().splitlines()) == 1  # one document, one line
    assert isinstance(json.loads(result.output), list)


def test_intraday_only_sync_refreshes_just_the_engine_bars(
    cli_env: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an intraday engine's scheduler runs every pass.

    The daily sync is stamped once a day, which is right for a daily engine and
    starves an intraday one: the live quote only ever forms the *current* bucket,
    so every completed bar since the morning sync exists only if something wrote
    it. This is the cheap write — engine universe only, no quotes, no daily bars.
    """
    from datetime import datetime, time, tzinfo
    from typing import Self

    from tests.test_engine import make_intraday_bars

    assert runner.invoke(app, ["init"]).exit_code == 0
    cli_env.add_symbol("AAA", price="100")
    result = runner.invoke(
        app,
        ["engine", "init", "--symbols", "AAA", "--timeframe", "5m", "--flat-at", "1555"],
    )
    assert result.exit_code == 0, result.output

    bars = make_intraday_bars([100.0, 101.0, 102.0])
    cli_env.add_intraday("AAA", "5m", bars)

    # The backfill window is anchored on "now", and the fake bars sit on a fixed
    # 2024 session grid. Freeze the clock inside that session so the window the
    # CLI computes is the one the bars fall in.
    import trd.services.sync as sync_module

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.combine(bars[-1].ts.date(), time(16, 0))

    monkeypatch.setattr(sync_module, "datetime", _Clock)

    result = runner.invoke(app, ["sync", "--intraday-only"])
    assert result.exit_code == 0, result.output
    assert "3" in result.output and "5m" in result.output


def test_intraday_only_sync_is_a_no_op_for_a_daily_engine(cli_env: FakeProvider) -> None:
    """The scheduler calls this unconditionally rather than parsing JSON in shell
    to decide, so a swing engine has to cost nothing and say so."""
    assert runner.invoke(app, ["init"]).exit_code == 0
    cli_env.add_symbol("AAA", price="100")
    assert runner.invoke(app, ["engine", "init", "--symbols", "AAA"]).exit_code == 0

    result = runner.invoke(app, ["sync", "--intraday-only"])
    assert result.exit_code == 0, result.output
    assert "No intraday engine configured" in result.output


def test_require_current_exits_nonzero_when_a_symbol_is_left_behind(
    cli_env: FakeProvider,
) -> None:
    """The guard the engine entrypoint stamps `.last-sync` on. A zero exit there
    means "the day is synced", and before this a symbol that lost the 09:30 race
    to the provider still produced one."""
    import json
    from datetime import date, timedelta
    from decimal import Decimal

    from trd.models import DailyBar

    def series(last: date) -> list[DailyBar]:
        return [
            DailyBar(
                date=last - timedelta(days=i),
                open=Decimal(100),
                high=Decimal(105),
                low=Decimal(99),
                close=Decimal(102),
                volume=1_000,
            )
            for i in range(5)
        ]

    today = date.today()
    assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["buy", "AAPL", "1", "--price", "100"]).exit_code == 0
    assert runner.invoke(app, ["buy", "NVDA", "1", "--price", "100"]).exit_code == 0
    cli_env.bars["AAPL"] = series(today - timedelta(days=1))  # lost the race
    cli_env.bars["NVDA"] = series(today)

    stale = runner.invoke(app, ["sync", "--require-current"])
    assert stale.exit_code == 1
    assert "AAPL" in stale.output

    payload = json.loads(runner.invoke(app, ["sync", "--json"]).output)
    assert payload["stale_symbols"] == ["AAPL"]

    # Once the provider catches up, the same command succeeds — this is what lets
    # the next 5-minute pass stamp the day instead of retrying forever.
    cli_env.bars["AAPL"] = series(today)
    assert runner.invoke(app, ["sync", "--require-current"]).exit_code == 0


def test_require_settled_exits_nonzero_on_a_morning_bar(cli_env: FakeProvider) -> None:
    """SB-1411: the close sync stamps on this. A current-but-morning bar passes
    --require-current and must fail --require-settled until it is the close."""
    from datetime import date
    from decimal import Decimal

    from trd.models import DailyBar

    def bar(close: str) -> list[DailyBar]:
        c = Decimal(close)
        return [DailyBar(date=date.today(), open=c, high=c, low=c, close=c, volume=1)]

    assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["buy", "AAPL", "1", "--price", "100"]).exit_code == 0
    quote = cli_env.get_quotes(["AAPL"])["AAPL"].price

    cli_env.bars["AAPL"] = bar(str(quote * Decimal("0.93")))
    assert runner.invoke(app, ["sync", "--require-current"]).exit_code == 0
    unsettled = runner.invoke(app, ["sync", "--require-settled"])
    assert unsettled.exit_code == 1
    assert "not the close yet for AAPL" in unsettled.output

    cli_env.bars["AAPL"] = bar(str(quote))
    assert runner.invoke(app, ["sync", "--require-settled"]).exit_code == 0
