"""アシスタントの土台とタスク管理のテスト。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import assistant
from assistant import db as dbm
from assistant.dates import parse_due
from assistant.feature import DailyJob, Feature
from assistant.features import tasks
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 6, 10, 0, tzinfo=JST)  # 水曜
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


def _message():
    return SimpleNamespace(reply_text=AsyncMock())


def _say(text):
    message = _message()
    handled = asyncio.run(assistant.handle(message, text))
    replies = [c.args[0] for c in message.reply_text.call_args_list]
    return handled, replies, message


# ── 期限の読み取り ─────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("来週の月曜までに", date(2027, 1, 11)),
    ("今週の金曜", date(2027, 1, 8)),
    ("金曜まで", date(2027, 1, 8)),
    ("水曜まで", date(2027, 1, 6)),       # 今日が水曜なら今日
    ("再来週の火曜", date(2027, 1, 19)),
    ("明日", date(2027, 1, 7)),
    ("1月20日", date(2027, 1, 20)),
    ("1/3", date(2028, 1, 3)),            # 過ぎた日付は来年
    ("3日後", date(2027, 1, 9)),
    ("今週中", date(2027, 1, 10)),
    ("月末", date(2027, 1, 31)),
    ("来月末", date(2027, 2, 28)),
    ("２０２７年２月１日", date(2027, 2, 1)),
])
def test_parse_due(text, expected):
    assert parse_due(text, TODAY)[0] == expected


def test_parse_due_none():
    assert parse_due("資料を確認する", TODAY) == (None, None)


# ── タスクの読み取り ───────────────────────────

@pytest.mark.parametrize("text, title, due, priority, minutes", [
    ("来週の月曜までに〇〇の資料確認しなきゃ", "〇〇の資料確認", date(2027, 1, 11), tasks.MEDIUM, 15),
    ("明日までに見積もりを作成しないと", "見積もりを作成", date(2027, 1, 7), tasks.HIGH, 60),
    ("至急 請求書の返信しなきゃ", "請求書の返信", None, tasks.HIGH, 15),
    ("いつか本棚の整理しないと", "本棚の整理", None, tasks.LOW, None),
    ("タスク追加: 部屋の掃除（30分）", "部屋の掃除", None, tasks.MEDIUM, 30),
    ("金曜までに企画書を2時間で書かなきゃ", "企画書を書く", date(2027, 1, 8), tasks.MEDIUM, 120),
])
def test_parse_task(text, title, due, priority, minutes):
    parsed = tasks.parse_task(text, TODAY)
    assert (parsed["due"], parsed["priority"], parsed["minutes"]) == (due, priority, minutes)
    assert parsed["title"].startswith(title)


@pytest.mark.parametrize("text", [
    "明日10時にメールを送らなきゃ",   # メールは従来の処理へ
    "Safariを開いて",
    "来週の月曜に渋谷で打ち合わせ",   # タスクの合図がない
    "までに",                        # 中身がない
])
def test_not_tasks(text):
    assert tasks.parse_task(text, TODAY) is None


# ── 会話 ───────────────────────────────────

def test_add_list_done_flow():
    handled, replies, message = _say("来週の月曜までに〇〇の資料確認しなきゃ")
    assert handled and "タスクに追加しました: 〇〇の資料確認" in replies[0]
    assert "1月11日（月）" in replies[0]
    assert message.reply_text.call_args.kwargs["reply_markup"] is not None

    _say("至急 請求書の返信しなきゃ")

    handled, replies, _ = _say("タスク")
    assert "未完了のタスク（2件）" in replies[0]
    # 期限のあるものが先
    assert replies[0].index("資料確認") < replies[0].index("請求書")

    handled, replies, _ = _say("1番終わった")
    assert "完了: 〇〇の資料確認" in replies[0] and "残り1件" in replies[0]

    handled, replies, _ = _say("請求書の返信 終わった")
    assert "完了: 請求書の返信" in replies[0]
    assert RT.db.open_tasks() == []


def test_done_with_unknown_title_falls_through():
    handled, replies, _ = _say("ビルド完了")
    assert handled is False


def test_done_with_ambiguous_title_asks_for_number():
    RT.db.add_task("資料確認 A")
    RT.db.add_task("資料確認 B")
    handled, replies, _ = _say("資料確認 終わった")
    assert handled and "番号で" in replies[0]


def test_undo_button_deletes_task():
    _say("明日までに見積もり作成しないと")
    task_id = RT.db.open_tasks()[0]["id"]
    query = SimpleNamespace(message=_message())
    asyncio.run(tasks.on_callback(query, f"undo:{task_id}"))
    assert RT.db.open_tasks() == []
    assert "取り消しました" in query.message.reply_text.call_args.args[0]


def test_list_marks_overdue_and_today():
    RT.db.add_task("昨日の分", TODAY - timedelta(days=1))
    RT.db.add_task("今日の分", TODAY)
    text = tasks.list_text(RT.db.open_tasks(), TODAY)
    assert "⚠️ 期限切れ" in text and "🔥 今日まで" in text


# ── 空き時間の提案 ─────────────────────────────

def test_suggest_with_stated_minutes():
    RT.db.add_task("長い作業", minutes=90)
    RT.db.add_task("短い返信", minutes=10, priority=tasks.MEDIUM)
    RT.db.add_task("期限切れの確認", TODAY - timedelta(days=1), minutes=20)
    handled, replies, _ = _say("30分空いた")
    assert handled
    text = replies[0]
    assert "短い返信" in text and "期限切れの確認" in text and "長い作業" not in text
    assert text.index("期限切れの確認") < text.index("短い返信")


def test_suggest_uses_calendar_gap():
    RT.db.add_task("15分の作業", minutes=15)
    RT.db.add_task("1時間の作業", minutes=60)
    events = [{"title": "会議", "start": (NOW + timedelta(minutes=40)).isoformat(),
               "end": (NOW + timedelta(minutes=100)).isoformat(), "all_day": False}]
    RT.helper = SimpleNamespace(available=lambda: True, events=lambda s, e: events)

    handled, replies, _ = _say("今何やればいい？")

    assert "次の予定まで40分" in replies[0]
    assert "15分の作業" in replies[0] and "1時間の作業" not in replies[0]


def test_suggest_during_event():
    events = [{"title": "会議", "start": (NOW - timedelta(minutes=10)).isoformat(),
               "end": (NOW + timedelta(minutes=20)).isoformat(), "all_day": False}]
    RT.helper = SimpleNamespace(available=lambda: True, events=lambda s, e: events)
    handled, replies, _ = _say("今何やればいい？")
    assert "予定の最中" in replies[0]


def test_suggest_without_calendar_asks_for_time():
    handled, replies, _ = _say("今何やればいい？")
    assert "空いている時間" in replies[0]


# ── 定期実行 ────────────────────────────────

def test_daily_job_runs_once_in_window(monkeypatch):
    calls = []

    async def run():
        calls.append(1)

    job = DailyJob("test_job", "test_time", "09:00", run)
    monkeypatch.setattr(assistant, "FEATURES", [Feature(name="t", jobs=[job])])

    for hh, mm in ((8, 59), (9, 0), (9, 10), (9, 40)):
        asyncio.run(assistant.run_due_jobs(NOW.replace(hour=hh, minute=mm)))
    assert calls == [1]

    RT.db.set("test_time", "off")
    asyncio.run(assistant.run_due_jobs((NOW + timedelta(days=1)).replace(hour=9, minute=1)))
    assert calls == [1]


def test_weekly_job_only_on_its_day(monkeypatch):
    calls = []

    async def run():
        calls.append(1)

    job = DailyJob("weekly", "weekly_time", "20:00", run, weekday=6)
    monkeypatch.setattr(assistant, "FEATURES", [Feature(name="t", jobs=[job])])
    asyncio.run(assistant.run_due_jobs(NOW.replace(hour=20, minute=5)))         # 水曜
    asyncio.run(assistant.run_due_jobs(datetime(2027, 1, 10, 20, 5, tzinfo=JST)))  # 日曜
    assert calls == [1]


def test_task_digest_notifies_due_tasks():
    sent = []
    RT.owner = lambda: 111
    RT.bot = SimpleNamespace(send_message=AsyncMock(side_effect=lambda **kw: sent.append(kw["text"])))
    RT.db.add_task("今日の分", TODAY)
    RT.db.add_task("来週の分", TODAY + timedelta(days=7))
    asyncio.run(tasks.daily_digest())
    assert len(sent) == 1 and "今日の分" in sent[0] and "来週の分" not in sent[0]


def test_times_command_changes_job_time():
    update = SimpleNamespace(message=_message())
    asyncio.run(assistant.cmd_times(update, SimpleNamespace(args=["task_digest", "8:30"])))
    assert RT.db.get("task_digest_time") == "08:30"
    asyncio.run(assistant.cmd_times(update, SimpleNamespace(args=[])))
    assert "task_digest: 毎日 08:30" in update.message.reply_text.call_args.args[0]
    asyncio.run(assistant.cmd_times(update, SimpleNamespace(args=["task_digest", "off"])))
    assert RT.db.get("task_digest_time") == "off"


def test_feature_error_is_reported(monkeypatch):
    async def broken(message, text):
        raise RuntimeError("x")

    monkeypatch.setattr(assistant, "FEATURES", [Feature(name="broken", handle=broken)])
    handled, replies, _ = _say("何か")
    assert handled and "エラー" in replies[0]


def test_callback_from_stranger_is_ignored():
    query = SimpleNamespace(data="as:tasks:undo:1", answer=AsyncMock(), message=_message(),
                            edit_message_reply_markup=AsyncMock())
    RT.db.add_task("消されない")
    asyncio.run(assistant.on_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=999)), None))
    assert len(RT.db.open_tasks()) == 1


def test_database_file_is_private(tmp_path):
    import stat
    database = dbm.Database(tmp_path / "a.db")
    assert stat.S_IMODE((tmp_path / "a.db").stat().st_mode) == 0o600
    assert database.get("x", "d") == "d"


# ── main.py とのつなぎ目 ────────────────────────

def test_main_routes_tasks_before_llm(monkeypatch):
    import main
    from jobs import JobQueue
    monkeypatch.setattr(main, "jobs", JobQueue())
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.agent, "plan", MagicMock(side_effect=AssertionError("LLMへ回さない")))
    update = SimpleNamespace(message=SimpleNamespace(text="", chat_id=111, reply_text=AsyncMock()),
                             effective_user=SimpleNamespace(id=111))
    asyncio.run(main.handle_text(update, "金曜までに企画書を書かなきゃ"))
    assert RT.db.open_tasks()[0]["title"].startswith("企画書")


def test_handlers_registered(monkeypatch):
    import main
    from telegram.ext import CallbackQueryHandler, CommandHandler
    monkeypatch.setattr(main, "TOKEN", "123:abc")
    app = main.build_application()
    commands = {c for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert {"tasks", "done", "times", "features"} <= commands
    assert any(isinstance(h, CallbackQueryHandler) and h.callback is assistant.on_callback for h in app.handlers[0])
