"""音声・Alexaの言い回しの正規化と、タスクの時間をカレンダーに確保する機能のテスト。カレンダーはモックする。"""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import assistant
from assistant import spoken
from assistant.features import timeblock
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 4, 10, 0, tzinfo=JST)  # 月曜


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


class FakeHelper:
    def __init__(self, events=()):
        self.events_list = list(events)
        self.added = []

    def available(self):
        return True

    def events(self, start, end):
        return list(self.events_list)

    def add_event(self, **kwargs):
        self.added.append(kwargs)
        return {"calendar": kwargs.get("calendar") or "仕事"}


def _event(title, start, minutes=60, **extra):
    return {"title": title, "start": start.isoformat(), "end": (start + timedelta(minutes=minutes)).isoformat(),
            "all_day": False, **extra}


def _say(text, voice=False):
    message = SimpleNamespace(reply_text=AsyncMock())
    handled = asyncio.run(assistant.handle(message, assistant.normalize_spoken(text) if voice else text))
    return handled, message.reply_text.call_args_list


def _press(payload):
    query = SimpleNamespace(data=f"as:timeblock:{payload}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(assistant.on_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=111)), None))
    return query.message.reply_text.call_args_list


def _buttons(call):
    return [b.callback_data.split(":", 2)[2] for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


# ── 言い回しの正規化 ───────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("えーと、来週の月曜までに資料確認しなきゃ。", "来週の月曜までに資料確認しなきゃ"),
    ("えっとタスク見せて", "タスク見せて"),
    ("じゃあ、タスク見せて", "タスク見せて"),
    ("三番終わった", "3番終わった"),
    ("3番、終わった。", "3番 終わった"),
    ("一番終わった", "1番終わった"),
    ("ランチ、九百五十円", "ランチ 950円"),
    ("コンビニ 1万2千円", "コンビニ 12000円"),
    ("千円", "1000円"),
    ("三十分空いた", "30分空いた"),
    ("十分空いた", "10分空いた"),
    ("二時半に打ち合わせ", "2時半に打ち合わせ"),
    ("タスク一覧を教えてください", "タスク一覧を教えて"),
    ("今日の予定を教えてもらえますか？", "今日の予定を教えて？"),
    ("ニュースをお願いします", "ニュース"),
    ("メモ、明日は傘を持っていく。", "メモ、明日は傘を持っていく"),
])
def test_normalize(raw, expected):
    assert spoken.normalize(raw) == expected


@pytest.mark.parametrize("text", [
    "一番大事なのは体調", "時間は十分ある", "一時的に止めて", "一日中雨", "よしこさんに連絡しなきゃ", "まあまあ",
])
def test_normalize_keeps_words_that_are_not_numbers_or_fillers(text):
    assert spoken.normalize(text) == text


def test_long_dictation_keeps_punctuation():
    text = "メモ、" + "今日の会議では、来月の予算について話し合った。" * 3
    assert "、来月" in spoken.normalize(text)


@pytest.mark.parametrize("text, value", [
    ("九百五十", 950), ("二千五百", 2500), ("1万2千", 12000), ("三万", 30000), ("十", 10), ("二十", 20), ("百", 100),
    ("950", None), ("万万", None),
])
def test_kanji_number(text, value):
    assert spoken.kanji_number(text) == value


def test_empty_text_stays():
    assert spoken.normalize("  ") == ""
    assert spoken.normalize("えーと") == "えーと"


# ── 音声の依頼が各機能に届く ─────────────────────────

@pytest.mark.parametrize("raw, reply", [
    ("えーと、来週の月曜までに資料確認しなきゃ。", "タスクに追加しました: 資料確認する"),
    ("今日のタスクは？", "未完了のタスク"),
    ("やること何が残ってる？", "未完了のタスク"),
    ("タスク一覧を教えてください", "未完了のタスク"),
    ("ランチ、九百五十円", "ランチ 950円"),
    ("タクシー代 二千五百円", "2,500円"),
    ("今月の支出を教えてくれる？", "支出"),
    ("三十分空いた", "30分"),
    ("毎週火曜日の朝八時にゴミ出しをリマインドしてください", "毎週火曜 08:00 に「ゴミ出し」"),
    ("今日の振り返りをお願い", "振り返り"),
])
def test_spoken_requests_reach_features(raw, reply):
    handled, calls = _say(raw, voice=True)
    assert handled
    assert any(reply in c.args[0] for c in calls)


def test_weekly_reminder_is_not_a_task():
    handled, calls = _say("毎週火曜の朝8時にゴミ出しをリマインドして")
    assert handled and "毎週火曜" in calls[-1].args[0]
    assert RT.db.open_tasks() == []


def test_spoken_done_by_number():
    _say("金曜までに企画書を書かなきゃ")
    task_id = RT.db.open_tasks()[0]["id"]
    kanji = "一二三四五六七八九"[task_id - 1]
    handled, calls = _say(f"えーと、{kanji}番、終わった。", voice=True)
    assert handled and "完了" in calls[-1].args[0]


def test_short_memo_saved_without_llm(monkeypatch):
    from assistant import notes
    monkeypatch.setattr(notes, "summarize", MagicMock(side_effect=AssertionError("短いメモは要約しない")))
    handled, calls = _say("メモ、明日は傘を持っていく。", voice=True)
    assert handled and "メモしました: 明日は傘を持っていく" in calls[-1].args[0]
    assert notes.search("傘")[0]["title"] == "明日は傘を持っていく"


def test_main_normalizes_only_voice(monkeypatch):
    import main
    seen = []

    async def fake_handle(message, text):
        seen.append(text)
        return True

    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.assistant, "handle", fake_handle)
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))
    asyncio.run(main.handle_text(update, "えーと、三番終わった。", from_voice=True))
    asyncio.run(main.handle_text(update, "えーと、三番終わった。"))
    assert seen == ["3番終わった", "えーと、三番終わった。"]


def test_voice_in_dev_mode_is_typed_as_is(monkeypatch):
    import main
    typed = []
    monkeypatch.setattr(main.app_context, "dev_mode", True)
    monkeypatch.setattr(main, "type_into_vscode_chat", typed.append)
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))
    asyncio.run(main.handle_text(update, "えーと、三番を直して", from_voice=True))
    assert typed == ["えーと、三番を直して"]


# ── 空き時間の計算 ─────────────────────────────

def test_open_slots_avoid_events_and_respect_hours():
    busy = timeblock.busy_ranges([_event("会議", NOW.replace(hour=10, minute=30), 90)], JST)
    task = {"id": 1, "due": date(2027, 1, 4).isoformat(), "minutes": 60}
    slots = list(timeblock.open_slots(busy, NOW, timeblock.deadline_of(task, NOW), 60))
    starts = [s.strftime("%H:%M") for s, _ in slots]
    # 10:15以降の30分区切り、会議（10:30〜12:00）を避け、18時までに終わる
    assert starts[0] == "12:00" and starts[-1] == "17:00"
    assert all(e <= NOW.replace(hour=18) for _, e in slots)


def test_candidates_spread_over_days_and_skip_weekends():
    task = {"id": 1, "due": None, "minutes": 30}
    slots = timeblock.candidates([], NOW, task)
    assert [s.date() for s, _ in slots] == [date(2027, 1, 4), date(2027, 1, 5), date(2027, 1, 6)]


def test_candidates_use_weekend_when_weekdays_are_full():
    saturday_now = datetime(2027, 1, 9, 8, 0, tzinfo=JST)
    task = {"id": 1, "due": date(2027, 1, 10).isoformat(), "minutes": 60}
    slots = timeblock.candidates([], saturday_now, task)
    assert slots and slots[0][0].weekday() == 5


def test_all_day_events_do_not_block():
    busy = timeblock.busy_ranges([{"title": "休み", "start": "2027-01-04", "end": "2027-01-05", "all_day": True}], JST)
    assert busy == []


def test_plan_batch_does_not_overlap_and_reports_missed():
    tasks = [{"id": 1, "title": "A", "due": "2027-01-04", "minutes": 120},
             {"id": 2, "title": "B", "due": "2027-01-04", "minutes": 120},
             {"id": 3, "title": "C", "due": "2027-01-04", "minutes": 480}]
    plan, missed = timeblock.plan_batch([], NOW, tasks)
    assert [p["title"] for p in plan] == ["A", "B"]
    assert plan[0]["end"] <= plan[1]["start"]
    assert [t["title"] for t in missed] == ["C"]


def test_focus_hours_setting():
    RT.db.set("focus_hours", "13:00-15:00")
    task = {"id": 1, "due": "2027-01-04", "minutes": 60}
    slots = list(timeblock.open_slots([], NOW, timeblock.deadline_of(task, NOW), 60))
    assert [s.strftime("%H:%M") for s, _ in slots] == ["13:00", "14:00"]


# ── 会話とボタン ──────────────────────────────

def test_one_task_to_calendar(monkeypatch):
    helper = FakeHelper([_event("会議", NOW.replace(hour=10, minute=30), 90)])
    monkeypatch.setattr(RT, "helper", helper)
    monkeypatch.setattr(RT, "calendar", lambda: "仕事")
    task_id = RT.db.add_task("資料確認", date(2027, 1, 6), 2, 60)

    handled, calls = _say(f"えーと、{task_id}番を予定に入れてください", voice=True)
    assert handled and "資料確認" in calls[-1].args[0]
    buttons = _buttons(calls[-1])
    assert len(buttons) == 4 and buttons[-1].startswith("no:")
    assert helper.added == []  # ボタンを押すまで登録しない

    replies = _press(buttons[0])
    assert "カレンダーに入れました" in replies[-1].args[0]
    added = helper.added[0]
    assert added["title"] == "📝 資料確認" and added["calendar"] == "仕事" and added["alarm_minutes"] == 10
    assert added["start"] == NOW.replace(hour=12) and added["end"] == NOW.replace(hour=13)
    assert timeblock.scheduled_at(task_id) == NOW.replace(hour=12)
    assert "📅01/04 12:00" in _say("タスク")[1][-1].args[0]

    # ボタンは1回だけ
    again = _press(buttons[1])
    assert "無効" in again[-1].args[0] and len(helper.added) == 1


def test_register_rechecks_calendar(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    task_id = RT.db.add_task("資料確認", date(2027, 1, 6), 2, 60)
    _, calls = _say(f"{task_id}番の時間を取って")
    first = _buttons(calls[-1])[0]
    # 提案の後に同じ時間へ予定が入った
    helper.events_list.append(_event("急な打ち合わせ", NOW.replace(hour=10, minute=30), 60))
    replies = _press(first)
    assert helper.added == [] and "別の予定" in replies[-1].args[0]


def test_task_by_title_and_non_task_passes_through(monkeypatch):
    monkeypatch.setattr(RT, "helper", FakeHelper())
    RT.db.add_task("請求書を送る", date(2027, 1, 6), 2, 15)
    handled, calls = _say("請求書を送るの時間を確保して")
    assert handled and "請求書を送る" in calls[-1].args[0]
    # タスクにない「歯医者」はAI秘書・従来の処理へ
    assert _say("明日10時に歯医者をカレンダーに入れて")[0] is False


def test_batch_to_calendar(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    RT.db.add_task("A", date(2027, 1, 5), 2, 60)
    RT.db.add_task("B", date(2027, 1, 4), 1, 30)
    RT.db.add_task("期限なし", None, 2, 30)
    RT.db.add_task("来月", date(2027, 2, 20), 2, 30)
    handled, calls = _say("今週のタスクを空き時間に入れて")
    text = calls[-1].args[0]
    assert handled and "B" in text and "A" in text and "期限なし" not in text and "来月" not in text
    buttons = _buttons(calls[-1])
    assert buttons[0].startswith("all:")
    _press(buttons[0])
    assert [a["title"] for a in helper.added] == ["📝 B", "📝 A"]
    # 入れたものは次のまとめに出さない
    assert "ありません" in _say("タスクを全部カレンダーに入れて")[1][-1].args[0]


def test_batch_reports_overdue(monkeypatch):
    monkeypatch.setattr(RT, "helper", FakeHelper())
    RT.db.add_task("過ぎた", date(2027, 1, 1), 2, 30)
    RT.db.add_task("今週", date(2027, 1, 8), 2, 30)
    _, calls = _say("タスクを空き時間に入れて")
    assert "期限切れ: 過ぎた" in calls[-1].args[0]


def test_overdue_single_task(monkeypatch):
    monkeypatch.setattr(RT, "helper", FakeHelper())
    task_id = RT.db.add_task("過ぎた", date(2027, 1, 1), 2, 30)
    _, calls = _say(f"{task_id}番を予定に入れて")
    assert "期限を過ぎて" in calls[-1].args[0]


def test_cancel_button(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    task_id = RT.db.add_task("資料確認", date(2027, 1, 6), 2, 60)
    _, calls = _say(f"{task_id}番を予定に入れて")
    replies = _press(_buttons(calls[-1])[-1])
    assert "入れませんでした" in replies[-1].args[0] and helper.added == []


def test_expired_proposal(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    task_id = RT.db.add_task("資料確認", date(2027, 1, 6), 2, 60)
    _, calls = _say(f"{task_id}番を予定に入れて")
    payload = _buttons(calls[-1])[0]
    key = "timeblock:" + payload.split(":")[1]
    data = json.loads(RT.db.get(key))
    data["created"] -= timeblock.PENDING_SECONDS + 1
    RT.db.set(key, json.dumps(data))
    assert "無効" in _press(payload)[-1].args[0] and helper.added == []


def test_without_helper():
    task_id = RT.db.add_task("資料確認", date(2027, 1, 6), 2, 60)
    handled, calls = _say(f"{task_id}番を予定に入れて")
    assert handled and "agent-helper" in calls[-1].args[0]


def test_unknown_task_number(monkeypatch):
    monkeypatch.setattr(RT, "helper", FakeHelper())
    handled, calls = _say("99番を予定に入れて")
    assert handled and "ありません" in calls[-1].args[0]


def test_new_task_offers_time_button(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    _, calls = _say("水曜までに資料確認しなきゃ")
    buttons = _buttons(calls[-1])
    assert buttons[0].startswith("undo:") and buttons[1].startswith("task:")
    replies = _press(buttons[1])
    assert "入れる枠を選んで" in replies[-1].args[0]


def test_new_task_without_due_or_helper_has_only_undo(monkeypatch):
    _, calls = _say("水曜までに資料確認しなきゃ")
    assert len(_buttons(calls[-1])) == 1
    monkeypatch.setattr(RT, "helper", FakeHelper())
    _, calls = _say("いつか部屋の片付けしなきゃ")
    assert len(_buttons(calls[-1])) == 1


def test_focus_command():
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(timeblock.cmd_focus(update, SimpleNamespace(args=["10:00〜17:30"])))
    assert RT.db.get("focus_hours") == "10:00-17:30"
    asyncio.run(timeblock.cmd_focus(update, SimpleNamespace(args=["18:00-09:00"])))
    assert "使い方" in update.message.reply_text.call_args.args[0]
    assert RT.db.get("focus_hours") == "10:00-17:30"


def test_setup_passes_calendar(tmp_path):
    assistant.setup(tmp_path, calendar=lambda: "家族")
    assert RT.calendar() == "家族"
