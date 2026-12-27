# Driving the engines from Telegram

The engine pushes fills to your chat. The bot makes that chat two-way: you can ask
what the book looks like and change what the engines watch, from a phone, without
opening a terminal.

## Where to type

**The direct chat with `@trd_engine_bot`.** Search the bot's name in Telegram and
open it — you do not create anything, and it is the same chat the trade alerts
arrive in.

Messages in a **group** are ignored, silently and deliberately: a group post
carries no reliable sender to authorize, and the alert channel stays one-way. If
the bot seems dead, this is the first thing to check — you are almost certainly
typing in a group.

Only your numeric Telegram user id can command it. Unknown senders get no reply
at all rather than a refusal: a refusal tells a scanner the bot is live and worth
attacking, while silence is indistinguishable from a dead token.

## Commands

Reads work with or without the slash — `status` and `/status` are the same.
Writes need the slash, because a verb and a symbol are easy to type by accident.

| Command | What you get |
|---|---|
| `status [engine]` | build, capacity, bar depth, P&L, money at risk |
| `book [engine]` | open positions and the scorecard, as last published |
| `positions [engine]` | same as `book` |
| `report [engine]` | per-strategy expectancy over closed trades |
| `engines` | which engines this bot drives |
| `help` | the list |
| `/add SYM [engine ...]` | put a name in the universe |
| `/rm SYM [engine ...]` | take a name out |

### Naming an engine

There are two — **`swing`** (daily bars, holds overnight) and **`day`** (5-minute
bars, flat by the bell). Every command takes an optional engine name:

```
status              both engines
status day          just the day engine
/add PLTR           add to both
/add PLTR swing     add to the swing engine only
```

Defaulting to **both** is the right bias: the universes are meant to agree, and
the common case really is "put this in front of both sets of rules". Naming one
is the exception, so naming is the thing you have to type.

## How fresh the answers are

**Reads answer from the last published snapshot, not from the database.** The bot
never opens DuckDB — it is single-writer, and the bot is resident while a scan is
not, so a connection held here would lock out the trading path and put a chat
feature in the way of a trade. Each scan publishes `status.json` and
`report.json`; the bot reads those. So a read is as fresh as the last scan: up to
five minutes old during the session, and from the 16:00 pass overnight.

**An add is checked before it is queued.** A ticker the provider does not know is
refused in the reply, and nothing is written:

```
/add FISERV
FISERV — no such symbol. Nothing queued; check the ticker and try again.
```

A known one is named back, so a typo that happens to be a real ticker is visible
too: `queued: add INTC (Intel Corporation) → swing, day`. If the provider cannot
be reached the add is queued anyway and the reply says it could not be verified —
a network blip must not block a legitimate add. `/rm` is never checked: dropping a
delisted name is exactly when the provider will not resolve it.

**Writes are queued, not applied.** `/add` and `/rm` drop a file in the engine's
`commands/` directory, and something drains it: the scan during the session
(within five minutes), and a dedicated job every ten minutes outside it. The reply
says which of those applies rather than guessing.

The split exists because DuckDB has one writer and the scan is the process that
safely holds it — so a chat command never opens the database itself, it leaves an
intent for something that already has the lock. A name added from chat is in the
universe for the very next scan, because the queue is drained *before* the scan
rather than after.

`/add` also pulls two years of history for that symbol alone and tells you whether
it clears the engine's warmup — a name in the universe with no bars is skipped
every pass and reads as a broken engine rather than one warming up.

## What arrives without you asking

Two things push into the chat on their own:

- **A fill**, when a position opens or closes. What happened, what it risked, why
  the rule fired.
- **The post-market report, once a day, after the close** — one message covering
  both engines. Today's booked P&L and how many trades closed, the running
  realized / unrealized / NET, the best and worst strategy by expectancy in R over
  the last 30 days, today's losses grouped by which exit rule fired, every trade
  that closed today with its legs — entry → exit, how long it was held, and the
  rule that ended it, best first — and what the open book loses if every stop hits.

The report is facts, not judgement: it says the day was down 40 and that three
stops did it, never whether taking those trades was a mistake. Read the periods
carefully — "TODAY" is cash booked by trades that *closed* today, while the open
book is priced *now*. `trd learn daily-report` defines every line, and if the
marks it is drawing on are stale it says so at the top instead of printing a
confident number. On a day the market did not open, nothing is sent at all.

## The live engine: /live, /buy, /sell (SB-2105)

```
/live        the live engine right now: worth, today $/%, cash, then
             🤖 ENGINE (the rules' picks) and 🧑 HUMAN (your human slots),
             each with positions, today's move, orders in flight, closes today
/buy AMD     buy AMD into a human slot
/sell AMD    sell a human-slot position (all of it)
```

`/live` reads `live.json`, which every live scan publishes, so it is up to five
minutes old. Positions are marked at live quotes. When the snapshot is more than
15 minutes old during the session, the reply opens with **STALE**.

`/buy` and `/sell` place nothing themselves. Each writes a queued command to the
live home only, and the live engine applies it within about 10 minutes: the
same code as `trd engine human buy` and `trd engine close`. It replies with the
size, stop and target, or with why it refused. Then the live runner places the
order and **your broker app's trade approval is the yes/no**. Nothing trades
without it.

- **Slash required, one symbol.** `buy AMD` (no slash) and `/buy AMD NVDA` are
  refused.
- **Human slots only.** `/sell` on a name the engine itself holds is refused. The
  rules manage that exit, and overriding them is `trd engine close` from a
  terminal.
- **Too old is refused.** A command that waited over 30 minutes in the queue is
  never placed late. Send it again.

## Buttons and reactions (SB-2326)

Some private messages carry buttons. A press does exactly what typing the
command would, through the same queue:

| Button | Where | Same as |
|---|---|---|
| 🏃 Let SYM run | a human target/exit sell waiting for your approval, and its nudges | `/run SYM` |
| 🟢 Dots · 💵 Live | the post-close human brief | `/dots` · `/live` |

- A press is checked against `TRD_BOT_ALLOWED_USER_IDS` before anything runs.
  Someone else's press is answered "Not allowed." and queues nothing.
- Once 🏃 has queued, its buttons turn into one that says so, so it cannot be
  pressed twice. The read buttons stay.
- Letting a pick run does not cancel a sell already waiting in the broker app:
  decline it there too.
- No button buys. A buy stays typed (`/buy`) and approved in the broker app.
- A command you type that gets queued is marked 👀; when the engine applies it,
  👍. A read (`/status`, `/live`) gets no reaction.

Buttons go on private messages only: `TelegramNotifier.send` refuses them on
the channel.

## What it deliberately will not do

Paper engines take no orders from chat: entries and exits stay with the rules.
The engine's own live trades are not touched from chat either.

## When it does not answer

| Symptom | Cause |
|---|---|
| No reply at all | Typing in a group, not the direct chat |
| No reply at all | Message came from a user id not on the allowlist |
| `Unknown engine 'x'` | Engine names are `swing` and `day` |
| Numbers look stale | Reads are as fresh as the last scan — check `status` for its timestamp |
| Nothing works, pod restarting | Two pollers. Telegram permits one `getUpdates` per token and 409s the rest — see the k3s README |

Operator-side checks:

```bash
kubectl logs -n trd -l component=bot -f
kubectl exec -n trd deploy/trd-engine-bot -- trd bot check

# and, without needing the cluster at all:
./scripts/telegram.sh check      # is the token live, and whose is it
./scripts/telegram.sh send "hi"  # prove the outbound path
```
