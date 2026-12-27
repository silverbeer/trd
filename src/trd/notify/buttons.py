"""The buttons trd puts on its private Telegram messages (SB-2326).

Each one names an action the command bot handles (`CommandBot._presses`), and
a press queues exactly what typing the command would. Buttons go on PRIVATE
messages only (`TelegramNotifier.send` refuses them elsewhere), and none of
them buys: a buy stays typed and approved in the broker app.
"""

from __future__ import annotations

from sb_notify import Action

DOTS = Action("🟢 Dots", action_id="trd.dots")
LIVE = Action("💵 Live", action_id="trd.live")
# Under the post-close human brief: the two reads that follow it.
BRIEF = (DOTS, LIVE)


def let_run(symbol: str) -> Action:
    """[🏃 Let SYM run] = '/run SYM': skip the target and time exits on a
    human position. A sell already waiting for approval must still be
    declined in the broker app."""
    return Action(f"🏃 Let {symbol} run", action_id="trd.run", payload=symbol)
