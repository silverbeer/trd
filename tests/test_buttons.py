"""Buttons on trd's Telegram messages and the presses that come back (SB-2326)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sb_notify.event import SETTLED_ACTION
from sb_notify.presses import REFUSED_TEXT

from trd.cli.app import _confirm_applied
from trd.notify.bot import CommandBot, EngineTarget, TelegramTransport
from trd.notify.buttons import BRIEF, LIVE, let_run
from trd.notify.telegram import CHANNEL, PRIVATE, TelegramNotifier
from trd.services.commands import AppliedCommand, CommandKind, QueuedCommand, enqueue, pending

from .conftest import capture_telegram
from .test_bot import ME, OTHER, FakeTransport, message


@pytest.fixture
def live_homes(tmp_path: Path) -> list[EngineTarget]:
    targets = [EngineTarget("swing", tmp_path / "swing"), EngineTarget("live", tmp_path / "live")]
    for target in targets:
        target.home.mkdir()
    (targets[0].home / "status.json").write_text(json.dumps({"mode": "paper"}))
    (targets[1].home / "status.json").write_text(json.dumps({"mode": "live"}))
    return targets


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def bot(live_homes: list[EngineTarget], tmp_path: Path, transport: FakeTransport) -> CommandBot:
    state = tmp_path / "state"
    state.mkdir()
    return CommandBot(
        transport=transport, engines=live_homes, allowed_user_ids={ME}, state_dir=state
    )


def press(data: str, update_id: int = 50, user_id: int = ME) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": user_id},
            "message": {"message_id": 900, "chat": {"id": user_id, "type": "private"}},
            "data": data,
        },
    }


# ------------------------------------------------------------------ buttons


def test_let_run_carries_the_symbol():
    action = let_run("NFLX")
    assert action.label == "🏃 Let NFLX run"
    assert action.callback_data == "trd.run|NFLX"


def test_brief_buttons_are_reads():
    assert [action.callback_data for action in BRIEF] == ["trd.dots", "trd.live"]


# ------------------------------------------------------------------ presses


def test_let_run_press_queues_what_typing_run_would(bot, live_homes, transport):
    bot.handle(press("trd.run|NFLX", update_id=50))
    (queued,) = pending(live_homes[1].home)
    assert (queued.kind, queued.symbol, queued.value) == (CommandKind.HUMAN_RUN, "NFLX", "on")
    assert queued.update_id == 50 and queued.user_id == ME and queued.message_id is None
    assert pending(live_homes[0].home) == []  # the paper engine never gets it

    typed = CommandBot(
        transport=FakeTransport(),
        engines=live_homes,
        allowed_user_ids={ME},
        state_dir=bot.state_dir,
    )
    for path in (live_homes[1].home / "commands").glob("*.json"):
        path.unlink()
    typed.handle(message("/run NFLX", update_id=50))
    (from_text,) = pending(live_homes[1].home)
    assert from_text.model_dump(exclude={"queued_at", "message_id"}) == queued.model_dump(
        exclude={"queued_at", "message_id"}
    )


def test_a_done_press_is_answered_and_its_buttons_settled(bot, transport):
    bot.handle(press("trd.run|NFLX"))
    assert transport.answers == [("cbq-50", "✅ queued: let NFLX run")]
    assert transport.settled == [(str(ME), "900", "✅ queued: let NFLX run")]


def test_a_strangers_press_is_refused_and_never_queued(bot, live_homes, transport):
    bot.handle(press("trd.run|NFLX", user_id=OTHER))
    assert pending(live_homes[1].home) == []
    assert transport.answers == [("cbq-50", REFUSED_TEXT)]
    assert transport.settled == [] and transport.sent == []


def test_a_bad_symbol_fails_without_queueing(bot, live_homes, transport):
    bot.handle(press("trd.run|../x"))
    assert pending(live_homes[1].home) == []
    assert transport.settled == []


def test_no_live_engine_says_so(tmp_path, transport):
    home = tmp_path / "swing"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    paper_only = CommandBot(
        transport=transport,
        engines=[EngineTarget("swing", home)],
        allowed_user_ids={ME},
        state_dir=state,
    )
    paper_only.handle(press("trd.run|NFLX"))
    assert pending(home) == []
    assert "No live engine" in transport.answers[0][1]


@pytest.mark.parametrize("data", ["trd.dots", "trd.live"])
def test_read_buttons_reply_and_stay(bot, transport, data):
    bot.handle(press(data))
    assert len(transport.sent) == 1 and transport.sent[0][0] == str(ME)
    assert transport.answers == [("cbq-50", "sent")]
    assert transport.settled == []


def test_a_settled_button_goes_nowhere(bot, live_homes, transport):
    bot.handle(press(SETTLED_ACTION))
    assert pending(live_homes[1].home) == [] and transport.sent == []
    assert len(transport.answers) == 1


def test_presses_move_the_offset(bot, transport):
    transport.batches = [[press("trd.dots", update_id=77)]]
    bot.poll_once(timeout=0)
    assert bot.offset() == 78


# ---------------------------------------------------------------- reactions


def test_a_queued_command_gets_eyes(bot, live_homes, transport):
    bot.handle(message("/run NFLX", update_id=61))
    assert transport.reactions == [(str(ME), 61, "👀")]
    (queued,) = pending(live_homes[1].home)
    assert queued.message_id == 61


def test_a_read_gets_no_reaction(bot, transport):
    bot.handle(message("/status", update_id=62))
    assert transport.reactions == []


def test_a_failed_reaction_does_not_lose_the_reply(bot, live_homes, transport):
    transport.fail_send = True  # the reply fails too: both are only logged
    bot.handle(message("/run NFLX", update_id=63))
    assert len(pending(live_homes[1].home)) == 1


def test_older_queue_files_have_no_message_id(tmp_path):
    path = enqueue(tmp_path, update_id=1, kind=CommandKind.ADD, symbol="aapl", user_id=ME)
    raw = json.loads(path.read_text())
    del raw["message_id"]
    assert QueuedCommand.model_validate(raw).message_id is None


def _applied(ok: bool = True, message_id: int | None = 61) -> AppliedCommand:
    command = QueuedCommand(
        update_id=61,
        kind=CommandKind.HUMAN_RUN,
        symbol="NFLX",
        user_id=ME,
        queued_at=datetime(2026, 12, 28, 10, 0),
        value="on",
        message_id=message_id,
    )
    return AppliedCommand(command=command, ok=ok, message="NFLX will run")


def test_applied_command_is_confirmed_and_marked_thumbs_up(monkeypatch):
    calls: list[dict] = []
    capture_telegram(monkeypatch, calls)
    _confirm_applied("t0ken", "💵 live", _applied())
    confirmation, reaction = calls
    assert confirmation["chat_id"] == str(ME) and "NFLX will run" in confirmation["text"]
    assert reaction == {
        "chat_id": str(ME),
        "message_id": 61,
        "reaction": [{"type": "emoji", "emoji": "👍"}],
    }


@pytest.mark.parametrize(("ok", "message_id"), [(False, 61), (True, None)])
def test_no_thumbs_up_when_refused_or_pressed(monkeypatch, ok, message_id):
    calls: list[dict] = []
    capture_telegram(monkeypatch, calls)
    _confirm_applied("t0ken", "💵 live", _applied(ok=ok, message_id=message_id))
    assert len(calls) == 1 and "reaction" not in calls[0]


# ------------------------------------------------------------------ sending


def test_buttons_go_on_private_messages(monkeypatch):
    calls: list[dict] = []
    capture_telegram(monkeypatch, calls)
    TelegramNotifier("t0ken", str(ME), audience=PRIVATE).send("hi", actions=(LIVE,))
    assert calls[0]["reply_markup"] == {
        "inline_keyboard": [[{"text": "💵 Live", "callback_data": "trd.live"}]]
    }


def test_buttons_are_refused_on_the_channel(monkeypatch):
    calls: list[dict] = []
    capture_telegram(monkeypatch, calls)
    with pytest.raises(ValueError, match="private"):
        TelegramNotifier("t0ken", "-100", audience=CHANNEL).send("hi", actions=(LIVE,))
    assert calls == []


def test_the_poller_asks_for_presses(monkeypatch):
    seen: list[dict] = []
    transport = TelegramTransport("t0ken")
    monkeypatch.setattr(
        transport, "_call", lambda method, payload, timeout: seen.append(payload) or []
    )
    transport.get_updates(offset=0, timeout=1)
    assert seen[0]["allowed_updates"] == ["message", "callback_query"]
