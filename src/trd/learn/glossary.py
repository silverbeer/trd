"""The learn-to-invest dictionary: every term trd shows and every formula trd
computes, with worked examples. Numbers on screen -> `trd learn <term>` -> the
exact formula used.

Indicator, entry-strategy and exit-rule entries are generated from their code
registries, so a rule's description lives with the rule and the dictionary
cannot drift from what actually runs. Everything else is written by hand,
because a concept like lookahead bias has no registry to read it from."""

from enum import StrEnum

from pydantic import BaseModel

from trd.engine import EXIT_RULES
from trd.engine import REGISTRY as STRATEGY_REGISTRY
from trd.indicators import REGISTRY as INDICATOR_REGISTRY


class Category(StrEnum):
    BASICS = "basics"
    RETURNS = "returns"
    DCA = "dca"
    INDICATORS = "indicators"
    ENGINE = "engine"
    ACCOUNTS_TAX = "accounts & tax"


class GlossaryEntry(BaseModel):
    key: str
    term: str
    category: Category
    definition: str
    formula: str | None = None
    example: str | None = None
    related: list[str] = []
    used_in: list[str] = []  # trd commands where this number appears


_ENTRIES: list[GlossaryEntry] = [
    # ── basics ────────────────────────────────────────────────────────────
    GlossaryEntry(
        key="pl",
        term="P&L (profit and loss)",
        category=Category.BASICS,
        definition=(
            "What you've made or lost on a position: current value minus what you paid. "
            "Unrealized until you sell."
        ),
        formula="P&L = market value - cost basis\nP&L% = P&L / cost basis x 100",
        example="Paid $2,000 for an ETF, now worth $2,600 -> P&L = +$600 (+30%).",
        related=["cost-basis", "unrealized", "xirr"],
        used_in=["trd portfolio", "trd lots", "trd dca show"],
    ),
    GlossaryEntry(
        key="unrealized",
        term="Unrealized vs realized",
        category=Category.BASICS,
        definition=(
            "Unrealized gains are paper gains — you still hold the shares and the price can "
            "change. Realized gains lock in when you sell, and only realized gains are taxed."
        ),
        example=(
            "A position down $4,000 unrealized is a real loss only if you sell at this price."
        ),
        related=["pl", "cost-basis"],
        used_in=["trd portfolio"],
    ),
    GlossaryEntry(
        key="cost-basis",
        term="Cost basis",
        category=Category.BASICS,
        definition=(
            "Total amount paid for what you currently hold, including fees. The anchor "
            "every gain/loss is measured against — and what the IRS cares about."
        ),
        formula="cost basis = sum over open lots of (quantity x price paid + fees)",
        example="Buy 10 @ $100 + $5 fee = $1,005 basis. Sell 5 (FIFO) -> remaining basis $502.50.",
        related=["fifo", "avg-cost", "pl"],
        used_in=["trd portfolio", "trd lots"],
    ),
    GlossaryEntry(
        key="fifo",
        term="FIFO lots",
        category=Category.BASICS,
        definition=(
            "First In, First Out: when you sell, your oldest shares are sold first. trd "
            "derives every holding from its transaction history this way — per account, "
            "so a sell at one broker never touches another broker's lots."
        ),
        formula=(
            "sell consumes lots oldest-first; a partially sold lot keeps a "
            "proportional share of its cost"
        ),
        example=(
            "Lots: 10 @ $100 (2020), 10 @ $200 (2024). Sell 15 -> 5 left from "
            "the 2024 lot, basis $1,000."
        ),
        related=["cost-basis", "avg-cost"],
        used_in=["trd lots", "trd portfolio"],
    ),
    GlossaryEntry(
        key="avg-cost",
        term="Average cost",
        category=Category.BASICS,
        definition="Cost basis divided by shares held — the per-share break-even before fees.",
        formula="avg cost = cost basis / quantity held",
        example="$1,420 basis / 40 shares = $35.50 per share.",
        related=["cost-basis", "fifo"],
        used_in=["trd portfolio", "trd lots", "trd dca show"],
    ),
    GlossaryEntry(
        key="day-change",
        term="Day change",
        category=Category.BASICS,
        definition="Today's move: current price vs yesterday's close, in dollars and percent.",
        formula=(
            "day change = (price - previous close) x quantity\nday change % = (price - "
            "previous close) / previous close x 100"
        ),
        related=["pl"],
        used_in=["trd portfolio", "trd watch ls"],
    ),
    GlossaryEntry(
        key="dividend",
        term="Dividend",
        category=Category.BASICS,
        definition=(
            "Cash a company pays per share, usually quarterly. SPY/QQQ yield roughly "
            "1-1.5%/year — invisible in price-only charts but real money."
        ),
        related=["drip", "adjusted-close"],
        used_in=["trd dca forecast (via adjusted closes)"],
    ),
    GlossaryEntry(
        key="drip",
        term="DRIP (dividend reinvestment)",
        category=Category.BASICS,
        definition=(
            "Automatically using each dividend to buy more shares (often fractions). Each "
            "reinvestment is a new lot — the tiny quarterly lots in a broker's history."
        ),
        example="A holding pays a $15 dividend -> the broker buys 0.217 more shares -> a new lot.",
        related=["dividend", "fifo"],
        used_in=["trd lots"],
    ),
    GlossaryEntry(
        key="paper-trading",
        term="Paper trading (simulation)",
        category=Category.BASICS,
        definition=(
            "Pretend money, real prices. trd simulation accounts run strategies on paper so "
            "you can compare ideas risk-free before committing real dollars."
        ),
        related=["dca", "benchmark"],
        used_in=["trd sim", "trd dca ls (type column)"],
    ),
    # ── returns ───────────────────────────────────────────────────────────
    GlossaryEntry(
        key="xirr",
        term="XIRR (money-weighted return)",
        category=Category.RETURNS,
        definition=(
            "The single annual rate that makes all your dated cashflows (buys out, value "
            "back) break even. THE honest metric for DCA: simple P&L% punishes recent "
            "contributions that haven't had time to grow; XIRR weights each dollar by how "
            "long it was invested."
        ),
        formula=(
            "solve r so that: sum of cashflow_i / (1+r)^(years_i) = 0\n"
            "buys are negative flows, current value is the final positive flow\n"
            "trd solves by bisection; needs 30+ days of history"
        ),
        example=(
            "$100/month for 12 months ($1,200 in), worth $1,290 at year end -> "
            "simple P&L% = 7.5%, but XIRR ~ 14%/yr — the average dollar was "
            "only invested ~6 months."
        ),
        related=["cagr", "pl"],
        used_in=["trd dca show", "trd dca backtest"],
    ),
    GlossaryEntry(
        key="cagr",
        term="CAGR / geometric mean return",
        category=Category.RETURNS,
        definition=(
            "Compound annual growth rate: the steady yearly rate that produces the same "
            "end result. Built from the geometric mean of period returns — the right way "
            "to average returns (arithmetic mean overstates: +50% then -50% is -25%, not 0%)."
        ),
        formula=("monthly: g = (product of (1+R_t))^(1/T) - 1\nannualized: CAGR = (1+g)^12 - 1"),
        example="Monthly returns +2%, -1%, +3% -> g = (1.02 x 0.99 x 1.03)^(1/3) - 1 = 1.32%/mo.",
        related=["xirr", "monte-carlo"],
        used_in=["trd dca forecast"],
    ),
    GlossaryEntry(
        key="benchmark",
        term="Benchmark (SPY same-dates)",
        category=Category.RETURNS,
        definition=(
            "What your exact contributions would be worth if every dollar had bought plain "
            "SPY on the same days instead. Answers: did my strategy beat doing nothing clever?"
        ),
        formula=(
            "for each contribution: spy shares += amount / SPY close that day\n"
            "benchmark value = total spy shares x SPY price today"
        ),
        related=["xirr", "dca"],
        used_in=["trd dca show", "trd dca status", "trd dca backtest"],
    ),
    GlossaryEntry(
        key="adjusted-close",
        term="Adjusted close",
        category=Category.RETURNS,
        definition=(
            "Historical price corrected for splits and dividends. Multi-year return math "
            "on raw closes silently drops dividends and breaks across splits — trd uses "
            "adjusted closes for all return/forecast math, raw prices for your ledger."
        ),
        example="SMH split 2024: raw chart shows a cliff; adjusted series is continuous.",
        related=["dividend", "cagr"],
        used_in=["trd dca forecast", "trd dca backtest"],
    ),
    GlossaryEntry(
        key="monte-carlo",
        term="Monte Carlo simulation (bootstrap)",
        category=Category.RETURNS,
        definition=(
            "Instead of one prediction, run thousands of randomized futures: each month "
            "draw a random month from your allocation's actual history. The spread of "
            "outcomes shows the uncertainty a single projection hides."
        ),
        formula=(
            "per trial, per month: value = (value + contribution) "
            "x (1 + randomly drawn historical monthly return)\n"
            "repeat 1,000 trials -> read percentiles of the outcomes"
        ),
        related=["percentiles", "cagr"],
        used_in=["trd dca forecast"],
    ),
    GlossaryEntry(
        key="percentiles",
        term="Percentile bands (p10/p50/p90)",
        category=Category.RETURNS,
        definition=(
            "Of 1,000 simulated futures: p10 = 10% ended below this (bad-case), p50 = "
            "median, p90 = 10% ended above (good-case). NOT guarantees — the band only "
            "reflects what your historical window contained."
        ),
        related=["monte-carlo"],
        used_in=["trd dca forecast"],
    ),
    GlossaryEntry(
        key="future-value",
        term="Future value of monthly investing",
        category=Category.RETURNS,
        definition=(
            "Closed-form projection of contributing C every month at steady monthly rate g "
            "(annuity-due: you contribute at the start of each month, then it grows)."
        ),
        formula=(
            "FV = V0 x (1+g)^M + C x ((1+g)^M - 1)/g x (1+g)\nV0 = today's value, M "
            "= months, C = monthly contribution"
        ),
        example="$100/mo for 10y at g=0.8%/mo -> FV ~ $19.4k on $12k contributed.",
        related=["cagr", "monte-carlo"],
        used_in=["trd dca forecast"],
    ),
    # ── dca ───────────────────────────────────────────────────────────────
    GlossaryEntry(
        key="dca",
        term="DCA (dollar-cost averaging)",
        category=Category.DCA,
        definition=(
            "Investing a fixed dollar amount on a fixed schedule regardless of price. You "
            "automatically buy more shares when prices are low, fewer when high — removes "
            "timing decisions and emotion. trd's flagship workflow."
        ),
        formula="shares bought each month = fixed $ amount / that day's price",
        example=(
            "$100 buys 0.139 SPY at $720, but 0.151 SPY at $660 — same "
            "habit, more shares when cheap."
        ),
        related=["xirr", "allocation", "benchmark"],
        used_in=["trd dca (everything)"],
    ),
    GlossaryEntry(
        key="allocation",
        term="Allocation / weights",
        category=Category.DCA,
        definition=(
            "How each contribution splits across holdings, in percent. Your plan: 40% SPY / "
            "40% QQQ / 10% SMH / 10% ARKX of every $100."
        ),
        formula="leg amount = monthly amount x weight / 100",
        related=["drift", "dca"],
        used_in=["trd dca set --alloc", "trd dca show"],
    ),
    GlossaryEntry(
        key="drift",
        term="Weight drift",
        category=Category.DCA,
        definition=(
            "How far a holding's actual share of your plan has wandered from its target "
            "weight, in percentage points. Winners drift overweight. Each fresh contribution "
            "at target weights partially pulls it back."
        ),
        formula=(
            "drift = actual weight - target weight\nactual weight = holding "
            "value / total plan value x 100"
        ),
        example=(
            "QQQ target 40%, now 47% of plan value -> drift +7pp "
            "(overweight — QQQ outran the rest)."
        ),
        related=["allocation", "rebalancing"],
        used_in=["trd dca show"],
    ),
    GlossaryEntry(
        key="rebalancing",
        term="Rebalancing",
        category=Category.DCA,
        definition=(
            "Restoring drifted weights back to target — selling overweight winners and/or "
            "buying underweight laggards. DCA plans partially self-rebalance because every "
            "contribution lands at target weights."
        ),
        related=["drift", "allocation"],
        used_in=["trd dca show (drift column tells you when)"],
    ),
    GlossaryEntry(
        key="cadence",
        term="Cadence (streak / missed months)",
        category=Category.DCA,
        definition=(
            "Consistency is DCA's whole engine. Streak = consecutive scheduled months "
            "invested; missed = due months skipped since the plan started."
        ),
        related=["dca"],
        used_in=["trd dca show"],
    ),
    GlossaryEntry(
        key="backtest",
        term="Backtest",
        category=Category.DCA,
        definition=(
            "Replaying a strategy against real history: 'if I had run this exact plan for "
            "the last N years, what would have happened?' Honest only with adjusted closes "
            "and disclosed windows — past performance still doesn't promise the future. "
            "The engine's backtest replays its live entry/exit rules bar by bar; treat its "
            "numbers as an upper bound (survivorship, no slippage or spread)."
        ),
        related=["adjusted-close", "monte-carlo", "benchmark"],
        used_in=["trd dca backtest", "trd engine backtest"],
    ),
    # ── accounts & tax ────────────────────────────────────────────────────
    GlossaryEntry(
        key="rsu",
        term="RSU (restricted stock unit)",
        category=Category.ACCOUNTS_TAX,
        definition=(
            "Employer stock that becomes yours on a vesting schedule. At vest it's taxed as "
            "income at that day's price — which is why cost basis = market value at vest."
        ),
        example=(
            "Each vest date is its own lot, with basis = the vest-day price "
            "(already taxed as income)."
        ),
        related=["espp", "cost-basis"],
        used_in=["trd lots"],
    ),
    GlossaryEntry(
        key="espp",
        term="ESPP (employee stock purchase plan)",
        category=Category.ACCOUNTS_TAX,
        definition=(
            "Buying employer stock through payroll, usually at a discount. Long-held ESPP "
            "shares often survive spinoffs, which split one position into several."
        ),
        related=["rsu", "fifo"],
        used_in=["trd lots"],
    ),
    GlossaryEntry(
        key="pdt",
        term="PDT rule (pattern day trader)",
        category=Category.ACCOUNTS_TAX,
        definition=(
            "FINRA rule: 4+ day-trades in 5 business days in a margin account flags you as a "
            "pattern day trader, requiring $25k minimum equity. The rule change you're "
            "watching before Phase 5 day-trading."
        ),
        related=["paper-trading"],
        used_in=["(Phase 5)"],
    ),
    GlossaryEntry(
        key="expense-ratio",
        term="Expense ratio",
        category=Category.ACCOUNTS_TAX,
        definition=(
            "An ETF's annual fee, baked into its price. SPY 0.09%, QQQ 0.20%, SMH 0.35%, "
            "ARKX 0.75% — your $100/month pays roughly 23 cents/year in fees per $100 held "
            "at your weights."
        ),
        formula="annual cost = holding value x expense ratio",
        related=["dca"],
        used_in=["(research — trd quote)"],
    ),
    GlossaryEntry(
        key="total-return",
        term="Total return (vs price return)",
        category=Category.RETURNS,
        definition=(
            "Everything the money earned: the price move PLUS the cash the holdings "
            "paid out. The headline 'am I up?' number — though it still ignores WHEN "
            "you invested (see xirr for the time-aware version).\n\n"
            "PRICE RETURN is the other half of the pair, and the difference is the "
            "whole point. Price return asks what the shares are worth against what they "
            "cost. Total return adds the dividends and interest that already left the "
            "position and landed as cash — money you have, which no share price can "
            "show.\n\n"
            "On a young book the gap is pennies. On an old one it is most of the "
            "result: a dividend-paying core held for a decade earns a large share of "
            "everything it makes through distributions, and a tracker reporting only "
            "price return would show a number that is quietly and increasingly low.\n\n"
            "The comparison is where it bites hardest. Judging your total return "
            "against an index's PRICE return flatters you; judging your price return "
            "against an index's total return does the opposite. Neither is a "
            "like-for-like answer to 'am I beating the market', which is the question "
            "the DCA plans exist to settle.\n\n"
            "trd cannot see a dividend until it is recorded — 'trd income add'. "
            "Reinvested (DRIP) distributions are different: they buy shares at a real "
            "price, so they are an ordinary 'trd buy' and are already in the cost "
            "basis. Recording one in both places counts it twice."
        ),
        formula=(
            "price return % = (value - cost basis) / cost basis x 100\n"
            "total return % = (value + income - cost basis) / cost basis x 100"
        ),
        example=(
            "$50,000 invested, now worth $62,500, having paid $1,400 in dividends -> "
            "price return +25.0%, total return (12,500 + 1,400)/50,000 = +27.8%."
        ),
        related=["pl", "xirr", "cost-basis", "income", "benchmark"],
        used_in=["trd dashboard", "trd portfolio"],
    ),
    GlossaryEntry(
        key="income",
        term="Income — dividends, interest, cash sweep",
        category=Category.RETURNS,
        definition=(
            "Cash a holding pays you, as opposed to the price going up. Three kinds "
            "trd records: a DIVIDEND paid by a stock or ETF, INTEREST on cash, and a "
            "broker's CASH SWEEP moving idle balances into a yield account.\n\n"
            "It is not a purchase, and that distinction is structural rather than "
            "cosmetic. A dividend creates no shares and consumes none, so it never "
            "touches the FIFO lot arithmetic that decides your cost basis and what a "
            "sale realises. It is stored in its own table for exactly that reason — a "
            "third value on buy/sell would reach every branch that matches on them.\n\n"
            "What it does change is every return that measures money rather than "
            "price: XIRR on the dashboard, on the equity curve, and on a DCA plan. "
            "Money arriving has the same sign as a sale without the share count "
            "moving, which is the whole of the arithmetic.\n\n"
            "A plan's share of a dividend is split by how much of that holding the "
            "plan actually bought, on the day it was paid. An account that holds SPY "
            "from three old one-off buys and one plan contribution should not credit "
            "the plan with the whole payment — and a plan that has never bought VOO "
            "gets none of VOO's dividend at all.\n\n"
            "REINVESTED dividends (DRIP) are not income here. They buy shares at a "
            "real price and belong in 'trd buy', where they become a lot with a cost "
            "basis. Recorded in both places, they are counted twice."
        ),
        formula=(
            "portfolio XIRR flows = buys (out) + sells (in) + income (in) + value today\n"
            "plan's share of a payment = plan shares held / account shares held, that day"
        ),
        example=(
            "'trd income add 2.50 --symbol VOO --account brokerage --date 2026-07-01'. A "
            "few dollars of payments over three months on a small account is "
            "rounding — and it is the cheapest this problem will ever be to fix."
        ),
        related=["total-return", "xirr", "cost-basis", "dca"],
        used_in=["trd income ls", "trd dashboard", "trd equity", "trd dca show"],
    ),
    GlossaryEntry(
        key="alpha",
        term="Alpha (vs the market)",
        category=Category.RETURNS,
        definition=(
            "How much better (or worse) you did than simply buying the S&P 500 with the "
            "same money on the same days. Positive alpha means your choices added value; "
            "negative means an index fund would have beaten you.\n\n"
            "One asymmetry to know about: the benchmark side is a PRICE return. trd "
            "values SPY from its price series and knows nothing of SPY's own "
            "distributions, while your side counts the dividends you have recorded. "
            "That makes alpha slightly generous to you. Stated rather than hidden — "
            "see total-return for why the two halves of a comparison have to match."
        ),
        formula="alpha = your total return % - S&P 500 same-dates return %",
        example="You +25.4%, S&P 500 +18.2% on the same contributions -> alpha = +7.2pp.",
        related=["benchmark", "total-return", "xirr"],
        used_in=["trd dashboard"],
    ),
    GlossaryEntry(
        key="concentration",
        term="Concentration risk",
        category=Category.RETURNS,
        definition=(
            "How much of your portfolio rides on a single position. One stock at 50%+ "
            "means your results are really a bet on that one company — diversification's "
            "opposite. trd flags a top holding at or above 25%."
        ),
        formula="largest weight = biggest holding value / total portfolio value x 100",
        example="One holding at 54.5% of the portfolio -> a concentrated single-stock bet.",
        related=["allocation", "drift", "rebalancing"],
        used_in=["trd dashboard --full"],
    ),
    GlossaryEntry(
        key="win-rate",
        term="Win rate",
        category=Category.RETURNS,
        definition=(
            "Share of your positions currently in the green. Interesting but secondary: "
            "a portfolio can have a low win rate and still win big if its few winners are "
            "large enough — one big winner can outweigh ten small losers."
        ),
        formula="win rate = positions up / (positions up + positions down) x 100",
        example="18 up, 15 down -> 18/33 = 55%.",
        related=["total-return", "expectancy", "r-multiple"],
        used_in=["trd dashboard --full", "trd engine report", "trd engine backtest"],
    ),
    # ── engine ────────────────────────────────────────────────────────────
    # The trading engine reports in units of risk, not dollars, because a $10
    # day trade and a $1,000 swing trade are only comparable once both are
    # expressed as multiples of what they put at risk.
    GlossaryEntry(
        key="r-multiple",
        term="R-multiple (R)",
        category=Category.ENGINE,
        definition=(
            "A trade's result measured in units of what it risked. 1R is the distance "
            "from entry to the initial stop, so +2R means the trade made twice what it "
            "stood to lose. This is how the engine compares a $10 day trade with a "
            "$1,000 swing trade — dollars would say nothing useful."
        ),
        formula=(
            "1R = entry price - initial stop  (risk per share)\n"
            "R-multiple = (exit price - entry price) / 1R"
        ),
        example=(
            "Bought at 100 with a stop at 95 -> 1R = $5. Sold at 110 -> "
            "R = (110-100)/5 = +2.0R. Stopped out at 95 instead -> -1.0R."
        ),
        related=["expectancy", "initial-stop", "profit-target", "trailing-stop"],
        used_in=["trd engine positions", "trd engine report", "trd engine backtest"],
    ),
    GlossaryEntry(
        key="expectancy",
        term="Expectancy",
        category=Category.ENGINE,
        definition=(
            "The average R a strategy earns per trade — the number to read first on any "
            "scorecard. Above 0 means the rule paid for the risk it took. It beats win "
            "rate because it accounts for size: 40% winners at +2R each is a good "
            "system, while 70% winners that give it all back on the losers is not.\n\n"
            "Expectancy needs a sample before it means anything. With a ~1.2R spread "
            "per trade, telling a 0.2R edge from noise takes roughly 144 trades per "
            "strategy — which is why 'trd engine backtest' exists."
        ),
        formula="expectancy = mean(R-multiple of every closed trade)",
        example=(
            "breakout over 286 backtested trades: +0.29R. Risking $100 a trade, that is "
            "about $29 of edge per trade before costs."
        ),
        related=["r-multiple", "win-rate", "backtest", "survivorship"],
        used_in=["trd engine report", "trd engine backtest"],
    ),
    GlossaryEntry(
        key="initial-stop",
        term="Initial stop",
        category=Category.ENGINE,
        definition=(
            "The price at which the engine admits the trade was wrong, set once at entry "
            "and never moved. Volatility-scaled via ATR, so a jumpy name gets a wider "
            "stop than a calm one and both risk about the same dollars.\n\n"
            "It never moves on purpose: 1R is measured from it, so a stop that drifted "
            "would make every closed trade's R-multiple mean something different and the "
            "scorecard would describe a risk profile the engine is not running."
        ),
        formula="initial stop = entry - stop_atr_mult x ATR(14)   (stop_atr_mult default 2.0)",
        example="Entry 100, ATR(14) = 2.50 -> stop = 100 - 2x2.50 = 95.00, so 1R = $5.",
        related=["r-multiple", "trailing-stop", "atr", "exit-stop"],
        used_in=["trd engine positions", "trd engine rules"],
    ),
    GlossaryEntry(
        key="trailing-stop",
        term="Trailing stop (chandelier)",
        category=Category.ENGINE,
        definition=(
            "A stop that rides up behind the highest close the trade has seen, locking in "
            "gains as they appear. It only takes over once it sits above the initial stop, "
            "so it can tighten risk but never widen it. In 'trd engine positions' an "
            "up-arrow on the stop means the trail is the one in force."
        ),
        formula=(
            "trail stop = highest close since entry - trail_atr_mult x ATR at entry\n"
            "in force only while trail stop > initial stop   (trail_atr_mult default 3.0)"
        ),
        example=(
            "Entry 100, ATR 2.50, initial stop 95. Price peaks at 115 -> trail = "
            "115 - 3x2.50 = 107.50, now above 95, so the trade cannot lose money."
        ),
        related=["initial-stop", "r-multiple", "atr", "exit-trail"],
        used_in=["trd engine positions", "trd engine rules"],
    ),
    GlossaryEntry(
        key="profit-target",
        term="Profit target",
        category=Category.ENGINE,
        definition=(
            "Where the engine takes the win, set as a multiple of the initial risk. A 2R "
            "target only needs to be right slightly more than a third of the time to "
            "break even — that arithmetic, not prediction, is what the engine is built on."
        ),
        formula="target = entry + target_r x (entry - initial stop)   (target_r default 2.0)",
        example="Entry 100, stop 95 -> 1R = $5 -> 2R target = 100 + 2x5 = 110.",
        related=["r-multiple", "initial-stop", "expectancy", "exit-target"],
        used_in=["trd engine positions", "trd engine rules"],
    ),
    GlossaryEntry(
        key="risk-at-stop",
        term="Money at risk (vs committed)",
        category=Category.ENGINE,
        definition=(
            "Two different numbers, and confusing them is how a book looks ten times "
            "more dangerous than it is. Committed is the cash tied up in open "
            "positions — unavailable, but not at risk. Money at risk is what is lost "
            "if every stop is hit, which is a small fraction of it: usually 10-20% of "
            "committed.\n\n"
            "It is measured from the current mark, not from entry, because that is the "
            "money still on the table — a trade already up 20% with a trailing stop "
            "above its entry risks giving back the gain, not the original stake. The "
            "stop used is the one actually in force: the chandelier stop once it "
            "overtakes the initial stop, the initial stop until then.\n\n"
            "Read it per position, not just as a total. Under exposure sizing every "
            "trade commits the same dollars but risks wildly different ones, because "
            "the stop distance is set by the name's volatility — a couple of positions "
            "routinely carry most of a whole book's risk. That gap is the concrete "
            "argument for risk sizing (--sizing risk), which equalises the risk and "
            "lets the committed capital float instead."
        ),
        formula=(
            "stop in force = max(initial stop, trailing stop)\n"
            "risk at stop  = max(0, (mark - stop in force) x remaining quantity)\n"
            "book risk     = sum over open positions"
        ),
        example=(
            "$1,000 committed at 100 with a stop at 94, now marked at 105 -> 10 shares "
            "x (105 - 94) = $110 at risk, not $1,000. If the trail has ridden up to 101, "
            "it is 10 x (105 - 101) = $40."
        ),
        related=["initial-stop", "trailing-stop", "position-sizing", "r-multiple"],
        used_in=["trd engine status", "trd engine positions"],
    ),
    GlossaryEntry(
        key="position-sizing",
        term="Position sizing (fixed dollar)",
        category=Category.ENGINE,
        definition=(
            "Every engine trade commits the same dollar amount, so no single name "
            "dominates the book. Share counts are fractional, which matters more than it "
            "sounds: rounding down to whole shares would give a $340 stock $680 of a "
            "$1,000 slot and a $1,278 stock nothing at all, so price alone would "
            "re-weight the portfolio and quietly drop the expensive half of the universe."
        ),
        formula="quantity = position_size / entry price   (rounded down to 6 decimals)",
        example="$1,000 slot, entry 340.12 -> 2.940138 shares, not 2.",
        related=["r-multiple", "paper-trading"],
        used_in=["trd engine init", "trd engine positions"],
    ),
    GlossaryEntry(
        key="max-drawdown",
        term="Maximum drawdown",
        category=Category.ENGINE,
        definition=(
            "The deepest peak-to-trough fall in account value over a period — the worst "
            "stretch you would have had to sit through. The number that decides whether a "
            "strategy is survivable in practice rather than just profitable on paper: a "
            "system returning +300% through a -50% drawdown is one most people abandon "
            "at the bottom."
        ),
        formula="drawdown% at each point = (value - running peak) / running peak x 100\n"
        "max drawdown = the most negative of those",
        example=(
            "Backtested equity peaks at 20,000 then falls to 14,080 before recovering -> "
            "max drawdown = -29.6%."
        ),
        related=["expectancy", "backtest", "equity-curve"],
        used_in=["trd equity", "trd engine backtest"],
    ),
    GlossaryEntry(
        key="earnings-blackout",
        term="Earnings blackout",
        category=Category.ENGINE,
        definition=(
            "The engine refuses new entries when a company reports within the next few "
            "days. A stop bounds the loss at 1R only while price moves continuously; an "
            "overnight earnings gap skips straight past the level, so a trade that "
            "believes it risks 1R can realise several — and because the scorecard averages "
            "R-multiples, a few of those quietly misdescribe the whole system's risk.\n\n"
            "Entries *after* a print stay allowed on purpose: the gap-and-volume day is "
            "exactly what the breakout rule exists to catch. This removes the coin flip, "
            "not the setup it creates."
        ),
        formula="blocked when 0 <= (next earnings date - today) <= earnings_blackout_days"
        "   (default 3)",
        example=(
            "NVDA reports in 2 days and momentum fires -> the signal is logged with its "
            "reason but not taken."
        ),
        related=["r-multiple", "initial-stop", "session-close"],
        used_in=["trd engine scan", "trd engine backtest", "trd earnings"],
    ),
    GlossaryEntry(
        key="settlement",
        term="Settlement (T+1) and settled cash",
        category=Category.ENGINE,
        definition=(
            "A trade happens on its trade date; the cash and shares actually change hands "
            "on its settlement date. For US stocks that is T+1 — one business day later. "
            "Until a sale settles, its proceeds are unsettled: the money is yours, but in "
            "a cash account it is not buying power yet. Settled cash is.\n\n"
            "A margin account papers over the gap with credit. A cash account has none, so "
            "proceeds cannot be reused the same day. Buying with unsettled proceeds and "
            "then selling that position before the proceeds settle is a good-faith "
            "violation — you sold something that was never fully paid for. Three in twelve "
            "months typically restricts the account for 90 days (one custodian's statement of "
            "the rule; check your broker's current terms). "
            "a broker's cash account leaves unsettled proceeds out of buying power "
            "altogether, so the order is simply rejected.\n\n"
            "That matters to the engine because it runs exits first and refills the freed "
            "slot in the same pass. Replayed on the swing paper book, 77% of entries "
            "needed proceeds from an exit earlier that day. With a capital set (trd "
            "engine cash --set), the scan, paper fills and the backtest all build this "
            "ledger and skip the same entries. trd has no holiday calendar, so around a "
            "market holiday its settle date is a day early; the broker's own buying power "
            "is the authority.\n\n"
            "The same ledger is what keeps a live engine clear of good-faith violations. "
            "Every live buy needs settled cash, so no position it holds was paid for with "
            "proceeds still in flight, and selling one the day it was bought is fine. The "
            "live exit path checks anyway and records a GOOD-FAITH VIOLATION RISK warning "
            "if a position's buy ever spent cash that settles after today — it should "
            "never fire, and it says so loudly if it does.\n\n"
            "A settlement bridge (trd engine cash --bridge N) is spare settled cash you keep "
            "in the broker account beyond the capital, so a refill need not wait a day. It "
            "fronts proceeds already on their way and nothing more: buying power is settled "
            "plus the smaller of the bridge and what is still settling, so the engine never "
            "spends money it has not made — only a day sooner. The bridged part is your own "
            "settled cash at the broker, so the buy was paid for in full and selling it the "
            "same day is no violation. Worth and return still read the capital alone. trd "
            "never sees the broker's cash: the bridge is your word for it, and keeping that "
            "much spare in the account is on you."
        ),
        formula=(
            "settle date = next weekday after the trade date\n"
            "settled     = capital - sum(buys: qty x price + fees)\n"
            "              + sum(sells settled by today: qty x price - fees)\n"
            "unsettled   = sum(sells not yet settled: qty x price - fees)\n"
            "buying power = settled + min(bridge, unsettled)   (bridge 0 = none)\n"
            "entry taken only if  plan qty x price <= buying power"
        ),
        example=(
            "$1,000 capital, fully invested. Friday a $500 position stops out at $480: "
            "settled stays $0, $480 unsettled, settles Monday. A signal Friday afternoon is "
            "logged but not taken; Monday the $480 is spendable. With a $500 bridge, "
            "buying power Friday is $0 + min($500, $480) = $480 and the signal is taken; "
            "settled reads -$480 (all bridged) until Monday's proceeds pay it back."
        ),
        related=["position-sizing", "risk-at-stop", "backtest", "kill-switch"],
        used_in=["trd engine cash", "trd engine status", "trd engine scan", "trd engine backtest"],
    ),
    GlossaryEntry(
        key="engine-performance",
        term="Engine performance (worth from capital)",
        category=Category.ENGINE,
        definition=(
            "What an engine is worth at each session's close, counted from the cash it "
            "started with. Its cash is fully on record — the capital, minus every buy, plus "
            "every sale — so worth is that cash plus whatever it held, marked at the close.\n\n"
            "A sale swaps shares for the same dollars, so it never moves worth. That is the "
            "difference from trd equity, which values holdings alone: on the day an engine "
            "takes profit, the shares leave the curve and the cash never arrives in it, so a "
            "winning day reads as a deep drawdown.\n\n"
            "Booked is P&L locked in by sells (FIFO); still open is the rest. SPY is shown "
            "from the close before the first fill, so both start from the same line. Today's "
            "row is marked at the latest stored bar until the close sync replaces it."
        ),
        formula=(
            "cash  = capital - sum(buys: qty x price + fees) + sum(sells: qty x price - fees)\n"
            "worth = cash + sum(held qty x close that session)\n"
            "since start = worth - capital   (and / capital for %)\n"
            "drawdown    = worth / running peak (capital included) - 1"
        ),
        example=(
            "$100 capital buys five $20 positions: cash $0, worth $100. They rise to $110: "
            "worth $110. Four are sold for $88: cash $88, one left worth $22, worth still $110."
        ),
        related=["settlement", "equity-curve", "max-drawdown"],
        used_in=["trd engine performance", "trd equity"],
    ),
    GlossaryEntry(
        key="kill-switch",
        term="Kill switch and hard caps (live engine)",
        category=Category.ENGINE,
        definition=(
            "The limits trd enforces on a live engine whatever its strategy config says — "
            "what has to exist before trade approvals are switched off and no person reads "
            "an order before it fills.\n\n"
            "The kill switch (trd engine halt / resume) stops all new buying: a halted scan "
            "writes no buy intents and the outbox emits nothing the engine decided. Exits "
            "are still decided and recorded, so the book shows what the engine wants. The "
            "one thing still handed over is a manual close (trd engine close) — your own "
            "exit, which is what a halt is usually for. It survives restarts, reconfiguring "
            "and a backup/restore.\n\n"
            "Four hard caps (trd engine guard) bound the buys: the most one order may cost, "
            "the most the engine may buy in a session, the most positions (and open buys) "
            "it may hold, and the loss at which it halts itself. Each is checked twice — "
            "the scan will not write a buy that breaks one, and the outbox withholds a "
            "pending buy that breaks one now, because a cap can be lowered after an order "
            "was written. Caps never withhold a sell: an exit that cannot be placed leaves "
            "a position unmanaged, which is the risk they exist to bound.\n\n"
            "The loss stop halts the engine when booked plus open P&L reaches -max-loss, "
            "checked on every live scan and fill ingest, with an alert. Resuming without "
            "raising the cap just halts it again on the next scan."
        ),
        formula=(
            "defaults at init --live:\n"
            "  max-order     = position size x 1.25\n"
            "  max-daily     = capital\n"
            "  max-positions = --max\n"
            "  max-loss      = 20% of capital\n"
            "a buy is refused when  notional > max-order\n"
            "                   or  bought today + notional > max-daily\n"
            "                   or  positions + open buys + 1 > max-positions\n"
            "halt when  realized + unrealized <= -max-loss"
        ),
        example=(
            "$100 live engine, $100 a trade: max-order $125, max-daily $100, max-loss $20. "
            "Its book falls to -$20.40 on a gap: the next scan halts it, writes no buys, "
            "and the alert chat hears why."
        ),
        related=["order-intent", "settlement", "risk-at-stop", "manual-close"],
        used_in=[
            "trd engine halt",
            "trd engine resume",
            "trd engine guard",
            "trd engine outbox",
            "trd engine status",
        ],
    ),
    GlossaryEntry(
        key="manual-close",
        term="Manual close (trd engine close)",
        category=Category.ENGINE,
        definition=(
            "Closing one engine position yourself, all of what is left, without corrupting "
            "the book. 'trd sell' cannot do it — the engine would still think it holds the "
            "position — and selling in the broker app leaves trd a fill it never asked for.\n\n"
            "A paper engine sells at the quote immediately. A live engine writes a sell order "
            "intent, exactly as an exit rule would, with the rule 'manual': nothing is sold "
            "until the broker fills it and you approve it in the app. It is handed over even "
            "while the engine is halted. An exit the engine already queued for the whole "
            "position is adopted — relabelled manual, the same order — since the runner may "
            "already have placed it; one already at the broker blocks the close. Either way "
            "the position is never sold twice. Run it instead of selling in the broker app, "
            "never after: a sale already made there needs the book fixed, not a second "
            "sell.\n\n"
            "The trade's money counts like any other. Its exit does not count for the "
            "strategy: the per-strategy scorecard (win rate, expectancy) leaves manual closes "
            "out, because crediting or blaming a rule for your decision would teach the "
            "wrong thing about the rule."
        ),
        example=(
            "A position is +0.8R and you want out before an announcement. trd engine close "
            "AAPL --reason 'before the event' records the sale with that reason; "
            "'trd engine report' scores the strategy without it."
        ),
        related=["order-intent", "kill-switch", "expectancy", "r-multiple"],
        used_in=["trd engine close", "trd engine outbox", "trd engine report"],
    ),
    GlossaryEntry(
        key="human-slot",
        term="Human slot (trd engine human)",
        category=Category.ENGINE,
        definition=(
            "A slot on the live engine where YOU choose the entry and the engine manages "
            "the exit. 'trd engine human buy SYM' sizes an order to one human slot, plans "
            "the stop and target from ATR exactly as an engine entry would, and hands it to "
            "the live runner; you approve it in your broker app. From the fill on it is an "
            "engine position like any other: stop, trailing stop, target, indicator and "
            "time exits all apply, and 'trd engine close' works on it.\n\n"
            "One capital, two sleeves. The human capital is ADDED to the engine's total, and "
            "each sleeve keeps its own T+1 settled-cash ledger and its own bridge, so a human "
            "buy never spends the engine's cash. The engine's slots, hard caps, kill switch "
            "and loss stop are the engine's alone: a human loss never halts the engine, and "
            "an engine halt never withholds a human order. The human sleeve has its own loss "
            "stop, which halts human BUYS only — exits keep running.\n\n"
            "A name has one owner at a time: the scan never buys a name in a human slot, and "
            "a human buy of a name the engine holds is refused. Human trades are left out of "
            "the per-strategy scorecard — the entry was yours, not a rule's."
        ),
        example=(
            "trd engine human set --slots 2 --capital 1000 adds two $500 slots and raises "
            "the total capital by $1,000. trd engine human buy NVDA --note 'post-earnings drift' "
            "queues the order; the engine's 2R target and 10-session time exit apply unless "
            "you 'let it run'."
        ),
        related=["let-run", "settlement", "kill-switch", "order-intent", "manual-close"],
        used_in=["trd engine human", "trd engine outbox", "trd engine positions"],
    ),
    GlossaryEntry(
        key="human-brief",
        term="Human-slot brief (trd engine human brief)",
        category=Category.ENGINE,
        definition=(
            "A post-close read for the entries YOU choose. Three blocks: the market state "
            "(six bounce signals, each on, off or unknown), the stretched names that have "
            "turned with the stop and target a human buy would get, and the flags that "
            "should stop you — earnings inside the hold, a name that already has an owner, "
            "no room in the sleeve.\n\n"
            "It is a screen and never an order: nothing is written, and 'trd engine human "
            "buy SYM' is still yours to run in session hours. It reads stored daily bars "
            "only, so it describes the last close, not the next open."
        ),
        example=(
            "After a 12% index sell-off the brief shows 0 of 6 signals on, 90 names "
            "stretched and one turned. That reads as: the selling has not shown it is "
            "done, and one name moved early."
        ),
        related=["bounce-signals", "stretched-and-turned", "human-slot"],
        used_in=["trd engine human brief"],
    ),
    GlossaryEntry(
        key="bounce-signals",
        term="Bounce signals (market state)",
        category=Category.ENGINE,
        definition=(
            "Six things that tend to show up before a sell-off turns, read from the last "
            "few sessions of the S&P 500, the VIX and the engine's universe. None is a "
            "forecast; each is a fact about bars already printed.\n\n"
            "VIX rolls over: the index makes a new low but the VIX (the market's fear "
            "gauge) does not make a new high — fear fading before price turns.\n"
            "Capitulation bar: a gap down of 1% or more that closes green on 1.5x average "
            "volume — forced sellers finished.\n"
            "Higher low: a second sell-off holds above a low at least 3 sessions old, then "
            "price closes through the prior session's high.\n"
            "Breadth thrust: breadth is the share of names closing up. A washout (15% or "
            "fewer) followed by a day when 80% or more rise.\n"
            "Leadership flip: on an up day, the fifth of names that fell hardest over the "
            "prior 10 sessions rises more than the fifth that held up best.\n"
            "RSI divergence: price makes a lower low while RSI (a 0-100 momentum gauge) "
            "makes a higher low — the selling is losing force."
        ),
        example=(
            "A sharp bounce with 0 of 6 on is a bounce inside a sell-off. The same bounce "
            "after a washout, a thrust and a higher low is one that has shown its work."
        ),
        related=["human-brief", "market-temperature", "rsi"],
        used_in=["trd engine human brief"],
    ),
    GlossaryEntry(
        key="stretched-and-turned",
        term="Stretched and turned (candidate screen)",
        category=Category.ENGINE,
        definition=(
            "The brief's candidate rule. Stretched: the close is 10% or more below the "
            "name's own 200-session average. Turned: it closed back above its 20-session "
            "average within 3 sessions, or it held a higher low and closed through the "
            "prior session's high. Both must hold on the same close.\n\n"
            "MEASURED 2026-11-22 over 10 years, 2,283 fresh firings: no edge over a "
            "random universe name bought the same day (-0.006R, SE 0.041, t -0.13), "
            "neither trigger better than the other, and being below the 4-year average "
            "added nothing (+0.07R either side of it). So the screen says where to look "
            "and nothing about what to buy. 'trd engine human study' re-runs the "
            "measurement on any home."
        ),
        formula=(
            "stretch = close / SMA(200) - 1 <= -10%, and (close > SMA(20) after a close at "
            "or below it within 3 sessions, or a higher low with close > prior high)"
        ),
        related=["human-brief", "entry-edge", "passed-signals"],
        used_in=["trd engine human brief", "trd engine human study"],
    ),
    GlossaryEntry(
        key="let-run",
        term="Let it run (human slots)",
        category=Category.ENGINE,
        definition=(
            "A flag on a human position that skips its profit target and its time exit. The "
            "initial stop, the trailing stop and the indicator exit still apply, so a winner "
            "leaves on the trail — which by then sits above the entry — and a loser still "
            "stops out. 'trd engine human run SYM' sets it, '--off' clears it. Human slots "
            "only: overriding a rule's exit on an engine position would blur what the rule "
            "is measured on."
        ),
        example=(
            "Your pick is at +1.8R and you think it has further to go. trd engine human run "
            "NVDA: the 2R target no longer sells it; a 3xATR pullback from its high does."
        ),
        related=["human-slot", "r-multiple"],
        used_in=["trd engine human run", "trd engine human"],
    ),
    GlossaryEntry(
        key="order-intent",
        term="Order intent (live engine)",
        category=Category.ENGINE,
        definition=(
            "An order the engine has decided to place but has not placed. A paper engine "
            "fills its own decisions at the price its scan saw. A live engine trades a real "
            "account, where the fill is the broker's: it comes later, at a price the scan "
            "did not see, and sometimes not at all. So a live scan writes an intent — side, "
            "quantity, the reference price it saw, and why — and changes nothing else.\n\n"
            "A buy intent carries its entry plan (stop, target, and the ATR the stop came "
            "from). When the fill arrives the position opens at the price actually paid and "
            "the stop is re-derived from that ATR, so the trade's R is measured from the real "
            "entry rather than from the price the scan hoped for. A sell intent names the "
            "exit rule that wanted it — or 'manual' when you asked for it with trd engine "
            "close; the position stays open until the sale fills.\n\n"
            "Until it is resolved an intent still claims what it asked for: an open buy "
            "holds a position slot, the symbol, its place in the day's entry budget and its "
            "cash in the settled-cash ledger; an open sell stops the engine asking to sell "
            "the same position twice. Each carries a ref id the broker uses to recognise a "
            "retry, so re-sending one cannot become two orders. With trade approvals on, the "
            "broker answers with an approval that lapses at the close that day (16:00 ET, "
            "13:00 on a half-day) — an intent nobody approved in time ends as expired.\n\n"
            "'trd engine fills' resolves them from a snapshot of the broker's orders and "
            "approvals: a fill writes the txn at the broker's price and opens or closes the "
            "position; a rejection, cancellation, declined or lapsed approval ends the intent "
            "and releases what it held. An unplaced or unapproved intent from an earlier "
            "session — or from today, once the session has closed — expires on its own; one "
            "the broker holds an order for waits for the broker's answer. Placing intents at the "
            "broker (the outbox) is not built yet."
        ),
        formula=(
            "notional            = quantity x ref price\n"
            "open                = pending | submitted | awaiting_approval\n"
            "slots in use        = open positions + open buy intents\n"
            "settled (live)      = ledger settled - sum(open buy intents' notional)\n"
            "stop at fill (1R)   = fill price - stop_atr_mult x atr_at_entry"
        ),
        example=(
            "A live scan sees AAPL at $200.00 and writes BUY 4.9 @ ~$200.00 ($980), stop "
            "$190.00 from a $5.00 ATR. Nothing is held yet, but the slot and the $980 are "
            "spoken for. It fills at $200.40: the position opens there, with its stop at "
            "$190.40 — one R is still $10.00/share."
        ),
        related=["settlement", "initial-stop", "r-multiple", "position-sizing"],
        used_in=[
            "trd engine intents",
            "trd engine fills",
            "trd engine scan",
            "trd engine status",
        ],
    ),
    GlossaryEntry(
        key="session-close",
        term="Flat by the bell (day mode)",
        category=Category.ENGINE,
        definition=(
            "A day-mode engine closes everything before the market shuts, holding no "
            "position overnight. This is the whole difference between a day engine and a "
            "swing engine: swing trades are designed to carry for days, day trades refuse "
            "to hold gap risk at all. Entries also stop 30 minutes before the flat time, "
            "since a fill that gets flattened minutes later just pays the spread twice."
        ),
        formula="flat_at_minute as HHMM in the engine's local time; 0 disables it (swing mode)",
        example="flat_at_minute = 1555 -> flat at 15:55, no new entries after 15:25.",
        related=["timeframe", "earnings-blackout", "exit-session-close", "paper-trading"],
        used_in=["trd engine init --flat-at", "trd engine rules"],
    ),
    GlossaryEntry(
        key="market-regime",
        term="Market regime filter",
        category=Category.ENGINE,
        definition=(
            "A gate on *new entries* that asks what the whole market is doing, not what "
            "one name is doing. Every entry strategy already checks that its own symbol is "
            "above its own 200-day; none of them ask whether the tape is falling. That gap "
            "matters because correlations converge in a selloff — five slots filled with "
            "whatever is still above its own average becomes one bet, not five. The gate "
            "blocks buying and nothing else: open positions keep running their exits, "
            "because a regime that stops you buying is not a reason to abandon a stop that "
            "is already working. Off by default, and missing data never blocks — a filter "
            "that halts trading because a sync failed looks identical to one that is working."
        ),
        formula=(
            "regime_sma = N: block entries while SPY close < SMA(N) of SPY; "
            "regime_vix_max = V: block entries while VIX close > V. 0 disables either."
        ),
        example=(
            "Backtested 8y on 25 names: off -> -37.3% max drawdown; SPY 100-day gate -> "
            "-16.1%, ending with 10% less money. Less profit, half the pain."
        ),
        related=["max-drawdown", "expectancy", "backtest", "timeframe"],
        used_in=[
            "trd engine init --regime-sma",
            "trd engine status",
            "trd engine backtest --regime",
        ],
    ),
    GlossaryEntry(
        key="timeframe",
        term="Timeframe (bar width)",
        category=Category.ENGINE,
        definition=(
            "How much time one bar covers, and therefore what every rule can see. A "
            "swing engine runs on daily bars; a day engine has to run on intraday ones. "
            "The reason is the stop: it is placed a multiple of ATR below the entry, and "
            "ATR measures how far a *bar* travels. Two daily ATRs is a move that takes "
            "days, so inside one session it is unreachable — the stop and target never "
            "fire and every trade ends up exiting on the clock, while the R-multiples "
            "still report as though the stop were doing the work. Bar counts follow the "
            "same logic: a 10-bar time stop is 10 days on a daily engine and 50 minutes "
            "on a 5-minute one."
        ),
        formula=(
            "1d (swing) or 5m/15m/30m/1h (day); "
            "stop = entry - stop_atr_mult x ATR(14) measured on that timeframe"
        ),
        example=(
            "5m bars, ATR 0.40 -> stop 0.80 below entry, reachable in an hour. "
            "Daily bars, ATR 4.00 -> stop 8.00 below entry, unreachable before the bell."
        ),
        related=["session-close", "atr", "r-multiple"],
        used_in=["trd engine init --timeframe", "trd engine status", "trd sync"],
    ),
    GlossaryEntry(
        key="daily-report",
        term="Post-market report",
        category=Category.ENGINE,
        definition=(
            "One message after the close, covering every engine, answering four "
            "questions in this order: am I up or down, what is working, what is not, "
            "and what is still exposed. A fill alert says a trade happened; only this "
            "says whether the day was any good.\n\n"
            "MONEY is the headline and the simplest thing in the message: what went "
            "in, what it is worth, and the difference. 'Invested' is the engine's "
            "bankroll — position size x slots, what it is allowed to have at work at "
            "once. It is used as the denominator rather than the dollars actually "
            "deployed because the deployed figure moves every time a slot fills or "
            "empties, and a percentage whose bottom half changes for reasons that are "
            "not performance is worse than no percentage. An engine on risk sizing has "
            "no bankroll in this sense — the capital committed floats with every stop "
            "distance — so the block says it does not know rather than quoting a total "
            "risked as if it were a total invested.\n\n"
            "The return is split, always, into 'cash booked' (money out of trades that "
            "are finished) and 'still open' (a gain on paper that can still evaporate). "
            "An engine up only because of open positions, while most of its closed "
            "trades lost money, is a different engine from one up on both, and a single "
            "NET cannot tell them apart.\n\n"
            "Read the periods precisely, because two appear in one message. TODAY is "
            "cash booked by trades that CLOSED today — a trade still running is not in "
            "it, however well it is doing. MONEY is every trade the engine has ever "
            "taken.\n\n"
            "WORKING and NOT WORKING name the best and worst strategy by expectancy in "
            "R over a trailing window (30 days by default), not by dollars — R is what "
            "makes a $200 day trade and a $2,000 swing comparable. A strategy with "
            "fewer than three closed trades in the window is not named at all: that is "
            "an expectancy, not evidence.\n\n"
            "Today's losses are grouped by the EXIT RULE that fired, never summed into "
            "one number. Three stops is a broken thesis; three session closes is a day "
            "engine that never got paid; one total cannot tell them apart.\n\n"
            "TODAY'S TRADES names every exit: what it made in dollars and in R, what it "
            "paid and sold for, how long it was on, and which rule ended it. Best first, "
            "ranked in R, so the top line is the win of the day and the bottom is the "
            "worst of it. Hold is denominated the way the engine thinks — sessions on a "
            "swing engine, elapsed time on an intraday one, because the same trade is "
            "'3 bars' and '19 minutes' and only one of those means anything to its "
            "reader. A long day is trimmed from the MIDDLE rather than the end: a "
            "best-first list cut to a prefix would hide every loser behind '+5 more'.\n\n"
            "OPEN BOOK is *now*, not the close: unrealized and money at risk are "
            "current, because reconstructing a point-in-time book would need marks the "
            "engine does not store. When the marks are behind — a symbol that lost the "
            "09:30 race keeps yesterday's close — the report says so at the top rather "
            "than printing a confident number, and it stays silent entirely on a date "
            "no engine has a bar for, so a market holiday never reports as a flat day."
        ),
        formula=(
            "today          = sum(booked P&L of positions closed on the date)\n"
            "trade order    = realized R, descending (dollars only break a tie)\n"
            "invested       = position size x max positions   (exposure sizing only)\n"
            "worth now      = invested + realized + unrealized\n"
            "return         = realized + unrealized  (NET);  % = NET / invested\n"
            "working/not    = max/min expectancy in R over the trailing window\n"
            "money at risk  = sum((mark - stop in force) x remaining qty), floored at 0"
        ),
        example=(
            "'swing +5.17 · 5 exits' — five trades closed today and together booked "
            "$5.17. The ten still open are not in that figure; they are in OPEN BOOK."
        ),
        related=[
            "risk-at-stop",
            "expectancy",
            "r-multiple",
            "paper-trading",
            "survivorship",
            "trade-verdict",
        ],
        used_in=["trd engine daily-report"],
    ),
    GlossaryEntry(
        key="mae",
        term="MAE — maximum adverse excursion (heat taken)",
        category=Category.ENGINE,
        definition=(
            "The worst a trade ever looked while it was on, in R. Entry at 100 with the "
            "stop at 90 is 1R = 10; if price traded down to 94 before turning, the trade "
            "took -0.6R of heat.\n\n"
            "It is the answer to 'did we enter too early'. A winner that first ran -0.9R "
            "was a bad entry that got lucky, and its +2R result cannot tell you that — "
            "only this can. Across many trades it also sizes the stop: if almost no "
            "winner ever takes more than -0.5R of heat, a 1R stop is paying for room the "
            "rule never uses.\n\n"
            "Measured on bar LOWS, not closes: a trade lives through the whole of every "
            "bar it is in, and measuring on closes would report a stop-out as a quiet "
            "-0.4R day.\n\n"
            "Which bars count is a timeframe question. The entry bar never does: the "
            "fill is at its close, so its low already happened. On daily bars the exit "
            "bar does, because the exit is at the bell. On intraday bars it does NOT: "
            "an exit at 12:00:14 has not lived through the 12:00 bar, and counting its "
            "low once scored a clean -1.8R stop-out as -7.5R because the crash came "
            "after the exit. The exit price itself is folded in as a point on the path, "
            "since the trade certainly got there. Bad prints — a single bar whose low "
            "sits far below both its neighbours — still land here, because the walk "
            "cannot tell a bad tick from a real one."
        ),
        formula="MAE = (min(lowest low while held, exit) - entry) / (entry - initial stop)",
        example=(
            "entry 100, stop 90, low of 94 on day 2, exited at 118: MAE -0.6R, result "
            "+1.8R. A good trade that was briefly a worrying one."
        ),
        related=["mfe", "capture", "r-multiple", "initial-stop"],
        used_in=["trd engine outcomes"],
    ),
    GlossaryEntry(
        key="mfe",
        term="MFE — maximum favourable excursion (best offered)",
        category=Category.ENGINE,
        definition=(
            "The best a trade ever looked, in R, and the bar it happened on. What was on "
            "the table, as opposed to what was taken off it.\n\n"
            "The bar index carries half the meaning. A +2R peak on bar 2 of a forty-bar "
            "hold says the exit rule is far too slow; the same peak on the last bar says "
            "it is not. Two trades with identical results and opposite lessons.\n\n"
            "Measured on bar HIGHS, for the same reason MAE uses lows."
        ),
        formula="MFE = (highest high while held - entry) / (entry - initial stop)",
        example=(
            "entry 100, stop 90, ran to 130 on day 3, exited at 108 on day 9: MFE +3.0R, "
            "result +0.8R. The entry was right and the exit gave back three quarters of it."
        ),
        related=["mae", "capture", "follow-through", "r-multiple"],
        used_in=["trd engine outcomes"],
    ),
    GlossaryEntry(
        key="agenda",
        term="Review agenda — which findings have earned a ticket",
        category=Category.ENGINE,
        definition=(
            "The review recomputes from scratch every night over a trailing window. It "
            "does not remember yesterday, so a problem that has been true for a month is "
            "reported as a fresh discovery every night — which is how a daily message "
            "stops being read, and why nothing gets done about any of it.\n\n"
            "The agenda is the memory. It reads the stored reviews back, groups every "
            "finding by its KEY, and asks whether it survived.\n\n"
            "The unit of a ticket is the key, not the night. `Finding.key` is built as "
            "`<detector>.<subject>` — capture.momentum, stop-room.pullback, filter.edge — "
            "and is deterministic, so recognising a repeat is a string comparison and not "
            "a judgement about whether two sentences mean the same thing. Measured over "
            "the first four stored sessions: 43 findings emitted, twelve distinct keys "
            "behind them. Filing one ticket per finding per night would produce roughly "
            "three hundred tickets a month describing twelve problems.\n\n"
            "Two bars, and a finding must clear both:\n"
            "  1. ENOUGH TRADES — not a hypothesis. Under 20 closed trades the review "
            "already labels it a hunch, and a hunch repeated on four nights is still one "
            "hunch: the same rolling analysis returning the same answer, not four "
            "independent samples.\n"
            "  2. ENOUGH NIGHTS — fired on at least 3 of the stored sessions AND still "
            "firing on the newest one.\n\n"
            "Three states:\n"
            "  READY    cleared both bars. This is work.\n"
            "  WATCHING firing, unproven. Named so it can be seen coming, never filed — "
            "a hypothesis that reads like a finding is how a backlog fills with work "
            "nobody should do. The wait says which bar is missing.\n"
            "  QUIET    fired in the window, absent from the newest session.\n\n"
            "QUIET is the reason to build this. A finding that stops firing after a rule "
            "changed is the only evidence in trd that the change did anything — without "
            "it you are guessing whether an edit helped. It is also why a persistent "
            "finding that has gone away is never READY: filing a ticket for a problem "
            "that has already fixed itself is worse than filing nothing.\n\n"
            "The numbers come from the NEWEST session a finding appeared in. An older n "
            "is not more evidence; it is the same analysis over a window that has since "
            "moved, and taking the largest would quote a sample the engine no longer has "
            "(capture.momentum ran 305 -> 256 -> 220 -> 198 over four sessions as older "
            "trades fell out of the 30-day window).\n\n"
            "Findings are filtered by their own `engine` field rather than by which "
            "database they were read from: snapshots written before SB-1061 carry both "
            "engines' findings in every payload, and those rows are still the only "
            "history there is.\n\n"
            "trd does not file the ticket. The command emits the agenda and something "
            "else files it — the same rule that keeps the broker's MCP session out of "
            "src/trd. No issue-tracker client, no API token in the cluster, and a nightly "
            "job that cannot fill a backlog unattended."
        ),
        formula=(
            "key       = <detector>.<subject>          e.g. capture.momentum\n"
            "identity  = (engine, key)\n"
            "READY     = still firing AND sessions >= 3 AND not a hypothesis\n"
            "WATCHING  = still firing AND (hypothesis OR sessions < 3)\n"
            "QUIET     = seen in the window, absent from the newest session"
        ),
        example=(
            "'capture.momentum · fired 4/4 sessions · n=198' -> READY. "
            "'stop-room.pullback · fired 4/4 · n=9 · HYPOTHESIS' -> WATCHING, waiting on "
            "closed trades, not on nights. 'early-exit.stop · fired 1 · last 2026-09-08' "
            "-> QUIET: it stopped, and that is the result."
        ),
        related=["daily-report", "expectancy", "r-multiple", "capture", "trade-verdict"],
        used_in=["trd engine agenda", "trd engine review"],
    ),
    GlossaryEntry(
        key="trade-verdict",
        term="Trade grades — what the buy found, what the exit kept",
        category=Category.ENGINE,
        definition=(
            "Two words beside every closed trade in 'trd engine review', turning the "
            "stored MAE/MFE/capture/follow-through arithmetic into a sentence. The Buy "
            "grade is about what the trade was ever OFFERED; the Exit grade is about "
            "what was done with it. Keeping them independent is what lets the review "
            "say 'good buy, bad exit' — the most common finding there is, and one a "
            "single profit-and-loss figure can never express.\n\n"
            "They describe, they do not judge. 'Went against us from the first bar and "
            "never showed a profit' is an observation about a price path and is true "
            "whatever anyone thinks of the rule. 'That was a bad decision' is a claim "
            "about a rule, needs a population behind it, and is what a FINDING with an "
            "n beside it is for. A trade can follow every rule correctly and still "
            "lose; grading trades one at a time as good or bad decisions teaches the "
            "opposite of what the measurement is for.\n\n"
            "BUY grades, read off MFE — the best the trade ever looked:\n"
            "  GOOD    offered a full R or more without first falling far against us\n"
            "  ROUGH   offered a full R, but only after taking half the heat to its "
            "stop — a good trade bought early\n"
            "  WEAK    went the right way and stopped short of a full R\n"
            "  BAD     never offered even half an R: there was no move to catch\n"
            "  UNKNOWN opened and closed inside one bar, so no price path is stored\n\n"
            "EXIT grades, read off capture and follow-through, in order of how directly "
            "each answers the question:\n"
            "  EARLY   price carried on a full R or more after we were out\n"
            "  LATE    handed back most of a move it had already been offered\n"
            "  GOOD    got out before a fall, or kept 70% or more of the best\n"
            "  OK      neither notable — the ordinary case, and most trades\n\n"
            "An UNKNOWN buy is not a data problem. A trade that opened and closed inside "
            "one five-minute bar has known endpoints and an unknown path between them, "
            "so its MFE is the exit price wearing a different name — grading the buy on "
            "it would say 'we were offered exactly what we took' about every such trade, "
            "a measurement that can only ever agree with itself. The exit is still "
            "graded there, because the bars AFTER it are real."
        ),
        formula=(
            "buy   GOOD  MFE >= 1R and MAE > -0.5R\n"
            "      ROUGH MFE >= 1R and MAE <= -0.5R\n"
            "      WEAK  0.5R <= MFE < 1R\n"
            "      BAD   MFE < 0.5R\n"
            "exit  EARLY follow-through >= +1R\n"
            "      LATE  capture < 40%  (and MFE >= 0.25R)\n"
            "      GOOD  follow-through <= -0.5R, or capture >= 70%\n"
            "      OK    otherwise"
        ),
        example=(
            "'AAPL -0.04 (-0.59R) · Buy ROUGH, Exit LATE' — it was offered +1.17R after "
            "first falling -1.15R against us, and closed at a loss: the move was there "
            "and the whole of it was handed back before the bell closed the position."
        ),
        related=["mae", "mfe", "capture", "follow-through", "r-multiple", "daily-report"],
        used_in=["trd engine review", "trd engine review-pack"],
    ),
    GlossaryEntry(
        key="capture",
        term="Capture",
        category=Category.ENGINE,
        definition=(
            "What share of the best it was ever offered a trade actually kept: booked R "
            "over MFE R. Low capture across many trades is the clearest statement there "
            "is that the problem is the EXITS, not the entries — the rules are finding "
            "moves and then not being paid for them.\n\n"
            "Pooled, never averaged. Averaging per-trade ratios divides by denominators "
            "that differ by orders of magnitude: a trade that peaked at +0.02R and "
            "stopped at -1R scores -50 on its own, and a handful of those drag the mean "
            "to nonsense (-507% on the live book, which looked like a finding and was an "
            "artefact). Summing both sides first asks the question that matters: of all "
            "the R this engine was ever offered, what share did it keep?\n\n"
            "Trades that never traded above their entry are excluded from both sides. "
            "You cannot give back what you were never offered, and counting them would "
            "blame the exit for an entry that never worked."
        ),
        formula="capture = sum(exit R) / sum(MFE R), over trades whose MFE > 0",
        example=(
            "45 swing trades were offered +27R in total and booked -1.4R of it: capture "
            "-5%. Every move the rules found was handed back."
        ),
        related=["mfe", "follow-through", "expectancy"],
        used_in=["trd engine outcomes"],
    ),
    GlossaryEntry(
        key="follow-through",
        term="Follow-through (after the exit)",
        category=Category.ENGINE,
        definition=(
            "Where price went AFTER the exit, in R from the exit price. The direct answer "
            "to 'did we get out too early': positive means the trade kept working without "
            "us.\n\n"
            "The horizon is the engine's own timeframe — five sessions on a swing engine, "
            "one hour on an intraday one, both roughly 'as long again as the trade lived'. "
            "Five sessions after a twenty-minute day trade is a different market, not a "
            "verdict on the exit.\n\n"
            "A trade that closed on the newest stored bar has no follow-through yet, and "
            "that is reported as unknown rather than as zero: 'it went nowhere' and 'we "
            "cannot see yet' are different answers, and only one of them belongs in an "
            "average."
        ),
        formula=(
            "follow-through = (close N bars after the exit - exit price) / risk per share\n"
            "N = 5 sessions (daily engine) or 60 minutes of bars (intraday)"
        ),
        example=(
            "sold at 110, price closed at 130 two sessions later, 1R = 10: +2.0R of "
            "follow-through. The exit rule left two more R on the table."
        ),
        related=["mfe", "capture", "r-multiple"],
        used_in=["trd engine outcomes"],
    ),
    GlossaryEntry(
        key="passed-signals",
        term="Passed signals (the counterfactual)",
        category=Category.ENGINE,
        definition=(
            "Every signal the engine recorded and did not act on, walked forward against "
            "the stop it would have used. The only measurement in trd that can say "
            "whether the rules filter junk or discard winners.\n\n"
            "Two things keep it honest. The counterfactual stop comes from the same "
            "`plan_entry` the live fill path uses, so a hypothetical R and a real R are "
            "the same unit. And every passed signal records whether the book was FULL "
            "when it fired: most of them could not have been taken at all, and counting "
            "their returns as money left on the table would be fiction. Compare 'taken' "
            "against 'passed (takeable)', never against 'passed'.\n\n"
            "The number to read is not the average return but which level came first — "
            "the 2R target or the 1R stop. An average calls a signal good on a path that "
            "ran -1.2R first, a path the engine would have stopped out of and never seen "
            "the end of. A bar that spans both levels is scored as the stop, because bar "
            "data cannot say which came first and a study that resolves its own ambiguity "
            "in its favour is worthless."
        ),
        formula=(
            "for each signal: walk the next N bars from the signal price\n"
            "  stop first  = a low <= price - 1R\n"
            "  target first = a high >= price + 2R\n"
            "capacity blocked = open positions at that instant >= max_positions"
        ),
        example=(
            "day engine: 9% of taken signals reached 2R before 1R, against 6% of the "
            "passed ones that could have been taken. The filter is adding a little, and "
            "the gap is small enough to be worth watching rather than trusting."
        ),
        related=["mae", "mfe", "expectancy", "survivorship"],
        used_in=["trd engine outcomes"],
    ),
    GlossaryEntry(
        key="entry-edge",
        term="Entry edge (vs a random entry)",
        category=Category.ENGINE,
        definition=(
            "Whether an entry rule's TIMING beats chance. Each signal the engine acted on "
            "is set beside K random entries in the same symbol on the same session, drawn "
            "only from bars the engine could have entered on, each priced with the stop "
            "plan_entry would have set and walked by the same function. Same name, same "
            "day, same unit: the only difference is when the entry happened, which is the "
            "one thing an entry rule claims to know.\n\n"
            "Paired per signal — each taken entry minus the mean of its own draws — so a "
            "strong day in a strong name lifts both sides and cancels. The edge carries a "
            "standard error over those differences; it is 'distinguishable' only past "
            "2 SE.\n\n"
            "Read net (MFE + MAE) first. An entry that finds bigger moves in BOTH "
            "directions has higher MFE and worse MAE than random and no net edge: it has "
            "found volatility, not direction. 2R-first and 1R-stop-first say the same "
            "thing in the terms the exits actually trade."
        ),
        formula=(
            "per taken signal s:  null(s) = mean over K random bars in the same session\n"
            "edge(s) = measure(s) - null(s)       measure = MFE, MAE, MFE+MAE, ...\n"
            "edge = mean(edge(s)),  SE = sd(edge(s)) / sqrt(n)"
        ),
        example=(
            "day engine, 891 taken signals: MFE +0.15R and MAE -0.16R vs random, both "
            "past 2 SE; net -0.01R +/-0.06. The rules pick moments that move more, not "
            "moments that move up."
        ),
        related=["mfe", "mae", "passed-signals", "survivorship"],
        used_in=["trd engine edge"],
    ),
    GlossaryEntry(
        key="rotation",
        term="Rotation (swap a cold holding for a blocked signal)",
        category=Category.ENGINE,
        definition=(
            "What a full book costs. When every slot is taken, a new signal is passed "
            "over. Rotation is the alternative: sell the COLDEST eligible holding and take "
            "the signal instead. 'trd engine rotation' prices that swap on the engine's "
            "own history before any rule does it for real.\n\n"
            "Per session with a full-book signal, the strongest blocked signal (highest "
            "score) is paired with the coldest eligible holding: past the indicator exit's "
            "grace period, not within 0.5R of its target, lowest R. Both legs trade at the "
            "signal bar's close. The candidate is walked to its stop, its target or the "
            "horizon; the holding is what keeping it did (its real exit if it closed "
            "inside the horizon). Edge = candidate % - keep % - round-trip cost, in "
            "percent of the slot, because one R of each leg is a different sum of money.\n\n"
            "Read the median beside the mean: one volatile name can carry the average. "
            "Under 20 swaps the result is a hypothesis.\n\n"
            "The rotation rule (rotate_min_score=S: 'trd engine backtest -p', and on a "
            "PAPER engine 'trd engine config set -p', which the scan then runs) is "
            "stricter than the study. A holding may be sold only when it was not bought "
            "this session, is not at its highest close since entry (still growing), is flat or "
            "slipping (R at most rotate_max_r, losers included), and the new signal outscores the "
            "signal that bought it by rotate_margin. Never in the first "
            "rotate_after_minutes of the session, and only on a green market: SPY above "
            "its rotate_regime_sma-day average (0 skips this half) and VIX not above "
            "regime_vix_max when that is set, even with the entry regime filter off. "
            "Missing SPY or VIX data means no swap, never a guess. The sale happens only "
            "if the new signal can then be bought, and the freed slot is its alone.\n\n"
            "The paper scan judges the market on YESTERDAY's close — it runs mid-session, "
            "before today's close exists — as an intraday backtest does; a daily backtest "
            "decides at the close and reads today's. It also refuses a market series more "
            "than five days old. A live engine does not rotate yet: the sell it would need "
            "is SB-1949. Rotation trades count in the scorecards, as the engine's own "
            "decision; 'trd engine what-if' leaves their exits out of its actual arm."
        ),
        formula=(
            "edge = (exit_c / close_c - 1) - (exit_h / close_h - 1) - cost\n"
            "exit_c = stop | target | last close in horizon (first touched; both = stop)\n"
            "exit_h = the holding's own exit if inside the horizon, else last close\n"
            "mean edge +/- SE over sessions; significant past 2 SE"
        ),
        example=(
            "50 swaps on a 10-slot swing book: candidates +0.9%, the holdings they would "
            "have replaced -2.1%, edge +2.9% +/-2.6 — positive in both halves of the "
            "window and not yet distinguishable from zero."
        ),
        related=["passed-signals", "expectancy", "r-multiple"],
        used_in=[
            "trd engine rotation",
            "trd engine backtest -p rotate_min_score=S",
            "trd engine config set -p rotate_min_score=S",
            "trd engine scan",
        ],
    ),
    GlossaryEntry(
        key="market-temperature",
        term="Market temperature",
        category=Category.ENGINE,
        definition=(
            "One read of what the whole market is doing TODAY, recorded with every scan: "
            "the S&P 500 (SPY) move from the prior close, breadth (the share of the "
            "engine's own universe trading up), and VIX with its move. Folded into "
            "cold / cool / neutral / warm / hot.\n\n"
            "Hot or cold needs the S&P and breadth to agree at full strength; one strong "
            "reading against a lukewarm other is only warm or cool, and the two pointing "
            "opposite ways is neutral. A VIX jump of 10% or more caps a green day at cool. "
            "Missing inputs are neutral, never guessed.\n\n"
            "It decides nothing. The regime gate is about the TREND (SPY vs its average); "
            "this is about the DAY. A rule may read it only once a backtest says it helps."
        ),
        formula=(
            "S&P:     >= +1.0% hot, >= +0.4% warm, mirrored below zero\n"
            "breadth: >= 70% up hot, >= 60% warm, <= 40% cool, <= 30% cold\n"
            "VIX:     up >= 10% on the day caps the label at cool"
        ),
        example=(
            "S&P +1.6% with 80% of the universe up: hot. S&P +0.8% while 7 of 10 names "
            "fall: neutral — the index is being carried by a few names."
        ),
        related=["passed-signals", "rotation"],
        used_in=["trd engine scan", "trd engine status", "trd engine live-report"],
    ),
    GlossaryEntry(
        key="survivorship",
        term="Survivorship bias",
        category=Category.ENGINE,
        definition=(
            "Backtesting today's watchlist over ten years only ever tests the companies "
            "that made it to today. The ones that were obvious buys in 2018 and later "
            "collapsed are simply absent, so results look better than any decision you "
            "could actually have made at the time. It is the main reason a backtest is an "
            "upper bound rather than a forecast — alongside paying no spread or slippage, "
            "and using prices that were retroactively adjusted for splits."
        ),
        example=(
            "A 15-name universe picked in 2026 replayed from 2016 never holds a name that "
            "went to zero in between, because it was never in the list."
        ),
        related=["backtest", "lookahead", "expectancy", "adjusted-close"],
        used_in=["trd engine backtest"],
    ),
    GlossaryEntry(
        key="lookahead",
        term="Lookahead bias",
        category=Category.ENGINE,
        definition=(
            "A backtest accidentally using information that did not exist yet — tomorrow's "
            "close, a later high — when deciding what to do today. It is the most "
            "dangerous bug in this kind of code because it does not look like a bug: it "
            "produces a spectacular edge and reads as success.\n\n"
            "trd guards against it structurally: at each step a strategy is handed only "
            "the bars up to and including that day, and a test rewrites the future to "
            "prove the decisions already made do not change."
        ),
        example=(
            "Checking a stop against a bar's low is honest; deciding to buy because the "
            "*next* bar gapped up is lookahead."
        ),
        related=["backtest", "survivorship", "expectancy"],
        used_in=["trd engine backtest"],
    ),
    GlossaryEntry(
        key="equity-curve",
        term="Equity curve",
        category=Category.ENGINE,
        definition=(
            "Account value plotted over time — cash plus the market value of everything "
            "held, marked at each day's close. The shape matters as much as the endpoint: "
            "two strategies can finish at the same number, one climbing steadily and the "
            "other lurching through drawdowns that would have been hard to hold."
        ),
        formula="value on a day = cash + sum(quantity x that day's close) for every open position",
        example="Starting 5,000 -> ending 19,776 over ten years, with a -29.6% worst stretch.",
        related=["max-drawdown", "xirr", "backtest"],
        used_in=["trd equity", "trd engine backtest"],
    ),
]


def _indicator_entries() -> list[GlossaryEntry]:
    entries = []
    for indicator in INDICATOR_REGISTRY.values():
        entries.append(
            GlossaryEntry(
                key=indicator.key,
                term=indicator.name,
                category=Category.INDICATORS,
                definition=indicator.description,
                related=["pl"],
                used_in=["trd indicators", "trd indicator info " + indicator.key],
            )
        )
    return entries


def _strategy_entries() -> list[GlossaryEntry]:
    """Entry rules, straight from the code registry — the same generated-not-copied
    treatment the indicators get, so a rule's description lives in one place."""
    return [
        GlossaryEntry(
            key=strategy.key.replace("_", "-"),
            term=f"{strategy.name} (entry rule)",
            category=Category.ENGINE,
            definition=strategy.description,
            formula=(
                f"trend filter reads {strategy.trend_sessions} sessions of daily bars; "
                f"the trigger reads {strategy.signal_sessions} sessions of the engine's "
                "own bars, whatever width those are"
            ),
            related=["expectancy", "r-multiple", "initial-stop"],
            used_in=["trd engine rules", "trd engine signals", "trd engine report"],
        )
        for strategy in STRATEGY_REGISTRY.values()
    ]


def _exit_entries() -> list[GlossaryEntry]:
    """Exit rules, in the fixed order they are checked. Keys are prefixed because
    bare 'stop' or 'time' are too generic to be useful dictionary entries."""
    return [
        GlossaryEntry(
            key=f"exit-{rule.key.replace('_', '-')}",
            term=f"{rule.name} (exit rule {i} of {len(EXIT_RULES)})",
            category=Category.ENGINE,
            definition=rule.description,
            related=["r-multiple", "initial-stop", "trailing-stop", "profit-target"],
            used_in=["trd engine rules", "trd engine positions"],
        )
        for i, rule in enumerate(EXIT_RULES, start=1)
    ]


GLOSSARY: dict[str, GlossaryEntry] = {
    e.key: e for e in _ENTRIES + _indicator_entries() + _strategy_entries() + _exit_entries()
}


def all_entries() -> list[GlossaryEntry]:
    return sorted(GLOSSARY.values(), key=lambda e: (e.category, e.key))


def lookup(query: str) -> GlossaryEntry | list[GlossaryEntry]:
    """Exact key match, else fuzzy candidates (substring on key or term).

    Underscores normalise to hyphens so the keys trd prints elsewhere resolve as
    typed: `trd engine report` shows `macd_cross`, and looking up exactly what is
    on screen has to work.
    """
    q = query.strip().lower().replace(" ", "-").replace("_", "-")
    if q in GLOSSARY:
        return GLOSSARY[q]
    plain = query.strip().lower()
    candidates = [e for e in all_entries() if plain in e.key.lower() or plain in e.term.lower()]
    return candidates
