"""AI秘書のテスト。agent-helper（カレンダーと地図）とTelegramはモックする。"""
import asyncio
import json
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from agent.process import CommandError
from jobs import JobQueue
from secretary import core as sec
from secretary import helper as sec_helper

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 2, 9, 0)
USER = 111


# ── 読み取り ─────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("1月10日14時に渋谷で打ち合わせ", ("打ち合わせ", date(2027, 1, 10), time(14), None, "渋谷", sec.OUTING)),
    ("明日10時に歯医者に行く", ("歯医者", date(2027, 1, 3), time(10), None, "歯医者", sec.OUTING)),
    ("1月10日14時から16時まで新宿で会議", ("会議", date(2027, 1, 10), time(14), time(16), "新宿", sec.OUTING)),
    ("1月5日の午後3時に横浜駅で友人と会う", ("友人と会う", date(2027, 1, 5), time(15), None, "横浜駅", sec.OUTING)),
    ("明日中に請求書を送る", ("請求書を送る", date(2027, 1, 3), None, None, None, sec.TASK)),
    ("明日やること 部屋の片付け", ("部屋の片付け", date(2027, 1, 3), None, None, None, sec.TASK)),
    ("明日15時に打ち合わせの予定を入れて", ("打ち合わせ", date(2027, 1, 3), time(15), None, None, sec.EVENT)),
    ("カレンダーに「歯医者」を1月8日10時に追加して", ("歯医者", date(2027, 1, 8), time(10), None, None, sec.EVENT)),
    ("１月１０日１４：３０に品川で面談", ("面談", date(2027, 1, 10), time(14, 30), None, "品川", sec.OUTING)),
])
def test_parse_appointment(text, expected):
    a = sec.parse_appointment(text, NOW)
    assert (a.title, a.day, a.start, a.end, a.location, a.kind) == expected


@pytest.mark.parametrize("text", [
    "明日10時にメールを送って",
    "明日の10時に画面のスクショ",
    "今日の予定を教えて",
    "Safariを開いて",
    "明日の天気は",
    "1月10日に渋谷を検索して",
])
def test_non_secretary_requests_are_left_alone(text):
    assert sec.parse_appointment(text, NOW) is None


def test_past_time_is_rejected():
    with pytest.raises(ValueError):
        sec.parse_appointment("今日8時に会議", NOW)


def test_outing_without_time_becomes_task():
    a = sec.parse_appointment("明日中に市役所で手続きをする", NOW)
    assert a.kind == sec.TASK and a.location == "市役所"


@pytest.mark.parametrize("text, expected", [
    ("今日の予定を教えて", date(2027, 1, 2)),
    ("明日の予定は？", date(2027, 1, 3)),
    ("1月5日の予定を教えて", date(2027, 1, 5)),
    ("明後日のスケジュール", date(2027, 1, 4)),
    ("明日10時に会議", None),
])
def test_parse_briefing(text, expected):
    assert sec.parse_briefing(text, NOW) == expected


def test_appointment_round_trip():
    a = sec.parse_appointment("1月10日14時から16時まで新宿で会議", NOW)
    assert sec.Appointment.from_dict(json.loads(json.dumps(a.to_dict()))) == a


# ── 移動の提案 ───────────────────────────────

def _route(minutes_by_mode, calls=None):
    def route(origin, destination, mode, arrive):
        if calls is not None:
            calls.append((origin, destination, mode, arrive))
        if isinstance(minutes_by_mode[mode], Exception):
            raise minutes_by_mode[mode]
        return {"minutes": minutes_by_mode[mode], "distance_m": 12000, "to_name": f"{destination}駅",
                "to_address": f"東京都 {destination}"}
    return route


OUTING = sec.Appointment("打ち合わせ", date(2027, 1, 10), time(14), None, "渋谷", sec.OUTING)


def test_two_options_with_departure_and_alarm():
    calls = []
    options, errors = sec.travel_options(OUTING, "東京都世田谷区", _route({sec.TRANSIT: 40, sec.CAR: 30}, calls), JST)

    assert errors == {}
    transit, car = options
    # 開始14:00の10分前(13:50)に着く → 電車40分なら13:10出発、アラームは50分前の12:20
    assert transit.depart == datetime(2027, 1, 10, 13, 10, tzinfo=JST)
    assert transit.alarm == datetime(2027, 1, 10, 12, 20, tzinfo=JST)
    assert car.depart == datetime(2027, 1, 10, 13, 20, tzinfo=JST)
    assert car.alarm == datetime(2027, 1, 10, 12, 30, tzinfo=JST)
    assert {c[2] for c in calls} == {sec.TRANSIT, sec.CAR}
    assert all(c[3] == datetime(2027, 1, 10, 13, 50, tzinfo=JST) for c in calls)
    assert "dirflg=r" in transit.maps_url and "dirflg=d" in car.maps_url


def test_one_mode_failing_keeps_the_other():
    options, errors = sec.travel_options(OUTING, "家", _route({sec.TRANSIT: 40, sec.CAR: RuntimeError("道路なし")}), JST)
    assert [o.mode for o in options] == [sec.TRANSIT]
    assert "道路なし" in errors[sec.CAR]


def test_option_round_trip():
    options, _ = sec.travel_options(OUTING, "家", _route({sec.TRANSIT: 40, sec.CAR: 30}), JST)
    assert sec.TravelOption.from_dict(json.loads(json.dumps(options[0].to_dict()))) == options[0]


def test_event_arguments_for_outing_alarm_is_50_minutes_before_departure():
    options, _ = sec.travel_options(OUTING, "家", _route({sec.TRANSIT: 40, sec.CAR: 30}), JST)
    args = sec.event_arguments(OUTING, JST, options[0])

    assert args["start"] == datetime(2027, 1, 10, 14, tzinfo=JST)
    assert args["end"] == datetime(2027, 1, 10, 15, tzinfo=JST)
    # アラーム12:20は開始14:00の100分前
    assert args["alarm_minutes"] == 100
    assert "13:10に出発" in args["notes"] and "電車" in args["notes"]
    assert args["location"] == "渋谷"


def test_event_arguments_for_task_is_all_day_with_morning_alarm():
    task = sec.Appointment("請求書を送る", date(2027, 1, 3), None, None, None, sec.TASK)
    args = sec.event_arguments(task, JST)
    assert args["all_day"] is True
    assert args["end"] - args["start"] == timedelta(days=1)
    assert args["alarm_minutes"] == -480  # 当日の8:00


def test_event_arguments_without_travel():
    event = sec.Appointment("打ち合わせ", date(2027, 1, 3), time(15), time(16, 30), None, sec.EVENT)
    args = sec.event_arguments(event, JST)
    assert args["alarm_minutes"] == sec.EVENT_ALARM_MINUTES
    assert args["end"] == datetime(2027, 1, 3, 16, 30, tzinfo=JST)


def test_proposal_text_shows_both_modes():
    options, _ = sec.travel_options(OUTING, "家", _route({sec.TRANSIT: 40, sec.CAR: 30}), JST)
    text = sec.proposal_text(OUTING, options, {})
    assert "電車" in text and "車" in text
    assert "13:10 に家を出る" in text and "12:20" in text
    assert "出発の50分前" in text


def test_proposal_without_home_asks_to_set_it():
    assert "/home" in sec.proposal_text(OUTING, [], {}, home_set=False)


def test_briefing_text_orders_and_includes_travel():
    events = [
        {"title": "会議", "start": "2027-01-10T14:00:00+09:00", "end": "2027-01-10T15:00:00+09:00",
         "all_day": False, "location": "渋谷", "notes": "移動: 電車（約40分）。13:10に出発。\n経路: x"},
        {"title": "請求書", "start": "2027-01-10T00:00:00+09:00", "end": "2027-01-11T00:00:00+09:00",
         "all_day": True, "location": "", "notes": ""},
    ]
    text = sec.briefing_text(date(2027, 1, 10), events, JST)
    assert "1月10日（日）の予定（2件）" in text
    assert "14:00〜15:00 会議（渋谷）" in text
    assert "電車（約40分）。13:10に出発" in text
    assert "☑ 請求書" in text


def test_briefing_text_empty():
    assert "予定はありません" in sec.briefing_text(date(2027, 1, 10), [], JST)


# ── agent-helper の呼び出し ──────────────────────

def test_helper_passes_values_as_arguments(monkeypatch):
    calls = []
    monkeypatch.setenv("AGENT_HELPER", "/opt/agent-helper")
    monkeypatch.setattr(sec_helper, "run_command",
                        lambda args, timeout: calls.append(args) or SimpleNamespace(stdout='{"id": "e1", "calendar": "仕事"}'))

    result = sec_helper.add_event("打ち合わせ; rm -rf /", datetime(2027, 1, 10, 14, tzinfo=JST),
                                  datetime(2027, 1, 10, 15, tzinfo=JST), location="渋谷", alarm_minutes=100,
                                  calendar="仕事")

    assert result["calendar"] == "仕事"
    args = calls[0]
    assert args[:2] == ["/opt/agent-helper", "add-event"]
    assert args[args.index("--title") + 1] == "打ち合わせ; rm -rf /"
    assert args[args.index("--start") + 1] == "2027-01-10T14:00:00+09:00"
    assert args[args.index("--alarm-minutes") + 1] == "100"
    assert "--all-day" not in args


def test_helper_errors(monkeypatch):
    def broken(args, timeout):
        raise CommandError("agent-helper が失敗しました: カレンダーへのアクセスが許可されていません")

    monkeypatch.setattr(sec_helper, "run_command", broken)
    with pytest.raises(sec_helper.HelperError, match="許可"):
        sec_helper.events(datetime(2027, 1, 1, tzinfo=JST), datetime(2027, 1, 2, tzinfo=JST))

    monkeypatch.setattr(sec_helper, "run_command", lambda args, timeout: SimpleNamespace(stdout="not json"))
    with pytest.raises(sec_helper.HelperError):
        sec_helper.route("a", "b", "transit", datetime(2027, 1, 1, tzinfo=JST))


def test_available(monkeypatch, tmp_path):
    binary = tmp_path / "agent-helper"
    monkeypatch.setenv("AGENT_HELPER", str(binary))
    assert not sec_helper.available()
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    assert sec_helper.available()


# ── Bot ──────────────────────────────────────

class FakeHelper:
    def __init__(self):
        self.added = []
        self.events_result = []

    def route(self, origin, destination, mode, arrive):
        return {"minutes": 40 if mode == sec.TRANSIT else 30, "distance_m": 10000,
                "to_name": f"{destination}駅", "to_address": destination}

    def add_event(self, title, start, end, all_day=False, location=None, notes=None, alarm_minutes=None, calendar=None):
        self.added.append(dict(title=title, start=start, end=end, all_day=all_day, location=location,
                               notes=notes, alarm_minutes=alarm_minutes, calendar=calendar))
        return {"id": "e1", "calendar": calendar or "ホーム"}

    def events(self, start, end):
        return self.events_result


@pytest.fixture
def bot(monkeypatch):
    fake = FakeHelper()
    monkeypatch.setattr(main, "jobs", JobQueue())
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main, "ALLOWED_TELEGRAM_USER_IDS", frozenset({USER}))
    monkeypatch.setattr(main.sec_helper, "available", lambda: True)
    monkeypatch.setattr(main.sec_helper, "route", fake.route)
    monkeypatch.setattr(main.sec_helper, "add_event", fake.add_event)
    monkeypatch.setattr(main.sec_helper, "events", fake.events)
    monkeypatch.setattr(main, "local_tz", lambda: JST)
    planned = MagicMock(side_effect=AssertionError("LLMへ回してはいけない"))
    monkeypatch.setattr(main.agent, "plan", planned)
    return fake


def _update(text):
    message = SimpleNamespace(text=text, chat_id=USER, reply_text=AsyncMock(), reply_photo=AsyncMock())
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=USER))


def _send(text):
    update = _update(text)
    asyncio.run(main.handle_text(update, text))
    return update


def _press(update, label_part):
    markup = update.message.reply_text.call_args_list[-1].kwargs["reply_markup"]
    button = next(b for row in markup.inline_keyboard for b in row if label_part in b.text)
    message = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(data=button.callback_data, message=message, answer=AsyncMock(),
                            edit_message_reply_markup=AsyncMock())
    asyncio.run(main.on_secretary_decision(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=USER)), None))
    return message


def _texts(message):
    return [c.args[0] for c in message.reply_text.call_args_list]


def test_outing_proposes_both_modes_and_registers_choice(bot, monkeypatch):
    main.store.set_setting("home_address", "東京都世田谷区")
    future = (datetime.now() + timedelta(days=3)).date()
    update = _send(f"{future.month}月{future.day}日14時に渋谷で打ち合わせ")

    proposal = _texts(update.message)[-1]
    assert "電車" in proposal and "車" in proposal and "出発の50分前" in proposal
    assert bot.added == []  # ボタンを押すまで登録しない

    result = _press(update, "電車")

    assert len(bot.added) == 1
    added = bot.added[0]
    assert added["title"] == "打ち合わせ" and added["location"] == "渋谷"
    assert added["alarm_minutes"] == 40 + sec.DEFAULT_BUFFER_MINUTES + sec.ALARM_BEFORE_DEPARTURE
    text = _texts(result)[-1]
    assert "登録しました" in text and "出発の50分前" in text
    assert main.store.recent_runs(1)[0]["route"] == "secretary:outing"


def test_car_choice_uses_car_time(bot):
    main.store.set_setting("home_address", "家")
    future = (datetime.now() + timedelta(days=3)).date()
    update = _send(f"{future.month}月{future.day}日14時に渋谷で打ち合わせ")
    _press(update, "車で登録")
    assert bot.added[0]["alarm_minutes"] == 30 + sec.DEFAULT_BUFFER_MINUTES + sec.ALARM_BEFORE_DEPARTURE
    assert "車（約30分）" in bot.added[0]["notes"]


def test_cancel_button_registers_nothing(bot):
    update = _send("明日中に請求書を送る")
    result = _press(update, "やめる")
    assert bot.added == []
    assert "登録しませんでした" in _texts(result)[-1]


def test_task_is_registered_all_day(bot):
    update = _send("明日中に請求書を送る")
    assert "その日のうちにやる用事" in _texts(update.message)[-1]
    _press(update, "登録")
    assert bot.added[0]["all_day"] is True and bot.added[0]["title"] == "請求書を送る"


def test_button_works_only_once(bot):
    update = _send("明日中に請求書を送る")
    _press(update, "登録")
    again = _press(update, "登録")
    assert len(bot.added) == 1
    assert "無効" in _texts(again)[-1]


def test_expired_proposal_is_refused(bot, monkeypatch):
    update = _send("明日中に請求書を送る")
    real = main.time.time
    monkeypatch.setattr(main.time, "time", lambda: real() + main.SECRETARY_TTL_SECONDS + 1)
    result = _press(update, "登録")
    assert bot.added == []
    assert "無効" in _texts(result)[-1]


def test_missing_home_asks_to_set(bot):
    future = (datetime.now() + timedelta(days=3)).date()
    update = _send(f"{future.month}月{future.day}日14時に渋谷で打ち合わせ")
    assert "/home" in _texts(update.message)[-1]


def test_calendar_setting_is_used(bot):
    main.store.set_setting("secretary_calendar", "仕事")
    update = _send("明日中に請求書を送る")
    _press(update, "登録")
    assert bot.added[0]["calendar"] == "仕事"


def test_briefing(bot):
    bot.events_result = [{"title": "会議", "start": "2027-01-10T14:00:00+09:00", "end": "2027-01-10T15:00:00+09:00",
                          "all_day": False, "location": "", "notes": ""}]
    update = _send("今日の予定を教えて")
    assert "会議" in _texts(update.message)[-1]


def test_without_helper_falls_back_to_normal_flow(monkeypatch):
    monkeypatch.setattr(main.sec_helper, "available", lambda: False)
    update = _update("明日中に請求書を送る")
    assert asyncio.run(main.handle_secretary(update, "明日中に請求書を送る")) is False

    update = _update("今日の予定を教えて")
    assert asyncio.run(main.handle_secretary(update, "今日の予定を教えて")) is True
    assert "未導入" in _texts(update.message)[-1]


def test_past_time_is_reported(bot):
    update = _update("今日0時に会議")
    assert asyncio.run(main.handle_secretary(update, "今日0時に会議")) is True
    assert "過去" in _texts(update.message)[-1]


# ── 設定と朝の通知 ─────────────────────────────

def _command(handler, *args):
    update = _update("")
    asyncio.run(handler(update, SimpleNamespace(args=list(args))))
    return _texts(update.message)[-1]


def test_home_brief_calendar_commands():
    assert "未設定" in _command(main.set_home)
    assert "設定しました" in _command(main.set_home, "東京都", "世田谷区")
    assert main.store.get_setting("home_address") == "東京都 世田谷区"

    assert "オフ" in _command(main.set_brief)
    assert "07:00" in _command(main.set_brief, "7:00")
    assert main.store.get_setting("brief_time") == "07:00"
    assert _command(main.set_brief, "25:00").startswith("使い方")
    assert "止めました" in _command(main.set_brief, "off")
    assert main.store.get_setting("brief_time") is None

    assert "仕事" in _command(main.set_calendar, "仕事")
    assert "既定" in _command(main.set_calendar, "default")


def test_morning_briefing_sent_once_per_day(bot, monkeypatch):
    main.store.set_setting("brief_time", "07:00")
    sent = []

    async def fake_send(message, day):
        sent.append((message.chat_id, day))

    monkeypatch.setattr(main, "send_briefing", fake_send)
    fake_bot = SimpleNamespace()

    asyncio.run(main.maybe_send_morning_briefing(fake_bot, now=datetime(2027, 1, 10, 6, 59)))
    asyncio.run(main.maybe_send_morning_briefing(fake_bot, now=datetime(2027, 1, 10, 7, 1)))
    asyncio.run(main.maybe_send_morning_briefing(fake_bot, now=datetime(2027, 1, 10, 7, 20)))
    asyncio.run(main.maybe_send_morning_briefing(fake_bot, now=datetime(2027, 1, 10, 9, 0)))

    assert sent == [(USER, date(2027, 1, 10))]


def test_secretary_handlers_are_registered(monkeypatch):
    from telegram.ext import CallbackQueryHandler, CommandHandler
    monkeypatch.setattr(main, "TOKEN", "123:abc")
    app = main.build_application()
    handlers = app.handlers[0]
    commands = {c for h in handlers if isinstance(h, CommandHandler) for c in h.commands}
    assert {"home", "brief", "calendar"} <= commands
    assert any(isinstance(h, CallbackQueryHandler) and h.callback is main.on_secretary_decision for h in handlers)
