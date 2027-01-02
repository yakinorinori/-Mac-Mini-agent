"""出発時刻のお知らせのテスト。カレンダーとTelegramはモックする。"""
import asyncio
import json
import time as clock
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import assistant
from assistant.features import departure
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
START = datetime(2027, 1, 10, 14, 0, tzinfo=JST)
OPTION = {"mode": "transit", "minutes": 35, "depart": (START - timedelta(minutes=45)).isoformat(),
          "alarm": (START - timedelta(minutes=95)).isoformat(), "destination": "渋谷駅",
          "maps_url": "https://maps.apple.com/?daddr=x", "distance_m": 0}


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def send_message(**kwargs):
        messages.append(kwargs)

    monkeypatch.setattr(RT, "bot", SimpleNamespace(send_message=send_message))
    monkeypatch.setattr(RT, "owner", lambda: 111)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))
    return messages


class Helper:
    def __init__(self, events=None, error=None):
        self._events, self._error = events, error

    def available(self):
        return True

    def events(self, start, end):
        if self._error:
            raise self._error
        return self._events or []


def _tick(at):
    asyncio.run(departure.tick(at))


def _schedule():
    return departure.schedule("打ち合わせ", START, OPTION, "渋谷")


def test_prepare_and_depart_notices(sent):
    _schedule()
    prepare, depart = START - timedelta(minutes=95), START - timedelta(minutes=45)
    _tick(prepare - timedelta(minutes=1))
    assert sent == []
    _tick(prepare)
    assert "🚶 そろそろ準備を: 14:00 打ち合わせ（渋谷）" in sent[0]["text"]
    assert "13:15 に家を出る（🚃 電車 約35分）" in sent[0]["text"] and "maps.apple.com" in sent[0]["text"]
    assert sent[0]["reply_markup"].inline_keyboard[0][0].callback_data.startswith("as:departure:mute:")
    _tick(prepare + timedelta(minutes=1))
    assert len(sent) == 1  # 同じお知らせは1回だけ
    _tick(depart)
    assert sent[1]["text"].startswith("🚪 出発の時間です: 14:00 打ち合わせ")
    _tick(depart + timedelta(minutes=2))
    assert len(sent) == 2


def test_late_tick_within_window_still_sends(sent):
    _schedule()
    _tick(START - timedelta(minutes=95) + timedelta(minutes=10))
    assert len(sent) == 1


def test_too_late_is_skipped(sent):
    _schedule()
    # Botが止まっていて、準備の時刻を大きく過ぎた（出発の時刻ちょうどに再開）
    _tick(START - timedelta(minutes=45))
    assert [m["text"][:1] for m in sent] == ["🚪"]
    _tick(START + timedelta(minutes=1))
    assert len(sent) == 1


def test_mute_button_stops_remaining(sent):
    row_id = _schedule()
    _tick(START - timedelta(minutes=95))
    query = SimpleNamespace(data=f"as:departure:mute:{row_id}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(assistant.on_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=111)), None))
    assert "やめました" in query.message.reply_text.call_args.args[0]
    _tick(START - timedelta(minutes=45))
    assert len(sent) == 1


def test_mute_by_voice(sent):
    _schedule()
    _tick(START - timedelta(minutes=95))
    message = SimpleNamespace(reply_text=AsyncMock())
    assert asyncio.run(assistant.voice_choice(message, "知らせないで"))
    _tick(START - timedelta(minutes=45))
    assert len(sent) == 1


def test_deleted_calendar_event_is_not_announced(sent, monkeypatch):
    monkeypatch.setattr(RT, "helper", Helper(events=[]))
    _schedule()
    _tick(START - timedelta(minutes=95))
    _tick(START - timedelta(minutes=45))
    assert sent == []


def test_event_still_on_calendar_is_announced(sent, monkeypatch):
    monkeypatch.setattr(RT, "helper", Helper(events=[{"title": "打ち合わせ", "start": START.isoformat(),
                                                      "end": (START + timedelta(hours=1)).isoformat()}]))
    _schedule()
    _tick(START - timedelta(minutes=95))
    assert len(sent) == 1


def test_calendar_error_still_announces(sent, monkeypatch):
    monkeypatch.setattr(RT, "helper", Helper(error=RuntimeError("x")))
    _schedule()
    _tick(START - timedelta(minutes=95))
    assert len(sent) == 1


def test_setting_off(sent):
    _schedule()
    RT.db.set(departure.SETTING, "off")
    _tick(START - timedelta(minutes=95))
    assert sent == []
    assert assistant.schedule_departure("別", START, OPTION) is False


def test_cleanup_old_rows():
    departure.schedule("昔", START - timedelta(days=3), OPTION)
    departure.schedule("今度", START, OPTION)
    departure.cleanup(START)
    assert [r["title"] for r in RT.db.rows("SELECT title FROM departures")] == ["今度"]


def test_depart_command_lists_upcoming(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: START - timedelta(days=1))
    _schedule()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(departure.cmd_depart(update, SimpleNamespace(args=[])))
    text = update.message.reply_text.call_args.args[0]
    assert "オン" in text and "01/10 13:15 出発 打ち合わせ" in text
    asyncio.run(departure.cmd_depart(update, SimpleNamespace(args=["off"])))
    assert "オフ" in update.message.reply_text.call_args.args[0]


# ── AI秘書の登録とのつなぎ目 ───────────────────────

def test_secretary_registration_schedules_departure(monkeypatch):
    import main
    from secretary import core as sec
    appointment = sec.Appointment("打ち合わせ", date(2027, 1, 10), time(14), None, "渋谷", sec.OUTING)
    option = sec.TravelOption.from_dict(OPTION)
    pending = {"appointment": appointment.to_dict(), "options": [option.to_dict()], "created": clock.time()}
    main.store.set_setting(main.SECRETARY_PREFIX + "abcd", json.dumps(pending))
    monkeypatch.setattr(main, "local_tz", lambda: JST)
    monkeypatch.setattr(main.sec_helper, "add_event", MagicMock(return_value={"calendar": "仕事"}))
    query = SimpleNamespace(data="sec:abcd:transit", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=next(iter(main.ALLOWED_TELEGRAM_USER_IDS), 111)))
    monkeypatch.setattr(main, "ALLOWED_TELEGRAM_USER_IDS", frozenset({update.effective_user.id}))
    asyncio.run(main.on_secretary_decision(update, None))
    assert "Telegramでも知らせます" in query.message.reply_text.call_args.args[0]
    rows = RT.db.rows("SELECT * FROM departures")
    assert rows[0]["title"] == "打ち合わせ" and rows[0]["start"] == START.isoformat() and rows[0]["location"] == "渋谷"
