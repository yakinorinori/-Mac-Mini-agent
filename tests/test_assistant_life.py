"""定期リマインダー、チェックリスト、支出の記録、レシートの写真のテスト。"""
import asyncio
import csv
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import assistant
from assistant.features import expenses, routines
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 12, 8, 0, tzinfo=JST)  # 火曜
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


@pytest.fixture
def sent():
    box = []
    RT.owner = lambda: 111
    RT.bot = SimpleNamespace(send_message=AsyncMock(side_effect=lambda **kw: box.append(kw)))
    return box


def _say(text):
    message = SimpleNamespace(reply_text=AsyncMock())
    handled = asyncio.run(assistant.handle(message, text))
    return handled, message.reply_text.call_args_list


# ── 定期リマインダー ───────────────────────────

@pytest.mark.parametrize("text, rule, at, title", [
    ("毎週火曜の8時にゴミ出しをリマインド", "weekly:1", "08:00", "ゴミ出し"),
    ("平日7時半に薬を飲むを通知して", "weekdays", "07:30", "薬を飲む"),
    ("毎月25日に定期購入の確認を知らせて", "monthly:25", "08:00", "定期購入の確認"),
    ("毎日夜10時にストレッチをリマインドして", "daily", "22:00", "ストレッチ"),
    ("毎月末に家賃の振込をリマインド", "month_end", "08:00", "家賃の振込"),
    ("土日の9:15に掃除をリマインド", "weekends", "09:15", "掃除"),
])
def test_parse_routine(text, rule, at, title):
    assert routines.parse_routine(text) == {"title": title, "rule": rule, "at": at}


@pytest.mark.parametrize("text", ["毎週火曜にゴミ出し", "ゴミ出しをリマインド", "毎月40日に何かをリマインド"])
def test_not_routines(text):
    assert routines.parse_routine(text) is None


@pytest.mark.parametrize("rule, day, expected", [
    ("weekly:1", date(2027, 1, 12), True),
    ("weekly:1", date(2027, 1, 13), False),
    ("weekdays", date(2027, 1, 16), False),
    ("weekends", date(2027, 1, 16), True),
    ("monthly:31", date(2027, 2, 28), True),   # 31日がない月は月末
    ("monthly:31", date(2027, 2, 27), False),
    ("month_end", date(2027, 1, 31), True),
])
def test_due_on(rule, day, expected):
    assert routines.due_on(rule, day) is expected


def test_routine_fires_once_at_its_time(sent):
    handled, calls = _say("毎週火曜の8時にゴミ出しをリマインド")
    assert handled and "毎週火曜 08:00" in calls[0].args[0]

    asyncio.run(routines.tick(NOW.replace(minute=0)))
    asyncio.run(routines.tick(NOW.replace(minute=0)))
    asyncio.run(routines.tick(NOW.replace(hour=9)))
    assert len(sent) == 1 and "ゴミ出し" in sent[0]["text"]
    assert sent[0]["reply_markup"].inline_keyboard[0][0].callback_data.startswith("as:routines:ack:")

    asyncio.run(routines.tick((NOW + timedelta(days=1)).replace(minute=0)))  # 水曜は鳴らない
    assert len(sent) == 1


def test_routine_command_list_and_delete():
    _say("平日7時半に薬を飲むを通知して")
    message = SimpleNamespace(reply_text=AsyncMock())
    asyncio.run(routines.cmd_routine(SimpleNamespace(message=message), SimpleNamespace(args=[])))
    assert "1. 平日 07:30 薬を飲む" in message.reply_text.call_args.args[0]
    asyncio.run(routines.cmd_routine(SimpleNamespace(message=message), SimpleNamespace(args=["del", "1"])))
    assert routines.routines() == []


# ── チェックリスト ───────────────────────────

def _press(payload):
    query = SimpleNamespace(data=f"as:routines:{payload}", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            edit_message_reply_markup=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(assistant.on_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=111)), None))
    return query


def test_checklist_create_toggle_reset():
    handled, calls = _say("チェックリスト 旅行の持ち物: 充電器、歯ブラシ、財布")
    assert handled and "旅行の持ち物（0/3）" in calls[0].args[0]
    markup = calls[0].kwargs["reply_markup"]
    first = markup.inline_keyboard[0][0].callback_data.split(":", 2)[2]

    query = _press(first)
    text, kwargs = query.edit_message_text.call_args.args[0], query.edit_message_text.call_args.kwargs
    assert "（1/3）" in text and kwargs["reply_markup"].inline_keyboard[0][0].text.startswith("✅")
    query.edit_message_reply_markup.assert_not_called()  # ボタンを残す

    list_id = first.split(":")[1]
    for i in (1, 2):
        query = _press(f"chk:{list_id}:{i}")
    assert "全部そろいました" in query.edit_message_text.call_args.args[0]

    query = _press(f"reset:{list_id}")
    assert "（0/3）" in query.edit_message_text.call_args.args[0]

    handled, calls = _say("旅行の持ち物リスト")
    assert handled and "旅行の持ち物（0/3）" in calls[0].args[0]


def test_unknown_checklist_falls_through():
    handled, _ = _say("買い物リスト")
    assert handled is False


def test_routine_with_same_named_checklist_attaches_it(sent):
    _say("チェックリスト 旅行の持ち物: 充電器、財布")
    _say("毎週火曜の8時に旅行の持ち物をリマインド")
    asyncio.run(routines.tick(NOW.replace(minute=0)))
    assert "旅行の持ち物（0/2）" in sent[0]["text"]
    assert "chk" in sent[0]["reply_markup"].inline_keyboard[0][0].callback_data


# ── 支出 ───────────────────────────────────

@pytest.mark.parametrize("text, item, amount, category, day, method", [
    ("ランチ 950円", "ランチ", 950, "食費", TODAY, None),
    ("昨日 タクシー 1,800円 カード", "タクシー", 1800, "交通", TODAY - timedelta(days=1), "カード"),
    ("¥1200 書籍", "書籍", 1200, "娯楽", TODAY, None),
    ("コンビニで324円", "コンビニ", 324, "食費", TODAY, None),
    ("電気代 8000円払った", "電気代", 8000, "光熱費", TODAY, None),
    ("1月10日 スタバ 620", "スタバ", 620, "食費", date(2027, 1, 10), None),
    ("１２００円 本 現金", "本", 1200, "娯楽", TODAY, "現金"),
])
def test_parse_expense(text, item, amount, category, day, method):
    parsed = expenses.parse_expense(text, TODAY)
    assert parsed == {"day": day, "item": item, "amount": amount, "category": category, "method": method}


@pytest.mark.parametrize("text", ["3番終わった", "10分ある", "明日10時に3000円の件で打ち合わせ", "ランチ 0円", "会議"])
def test_not_expenses(text):
    assert expenses.parse_expense(text, TODAY) is None


def test_record_summary_undo_and_csv(tmp_path):
    handled, calls = _say("ランチ 950円")
    assert handled and "記録しました: ランチ 950円（食費）" in calls[0].args[0] and "今月の合計: 950円" in calls[0].args[0]
    _say("タクシー 1,800円 カード")
    _say("電気代 8000円")
    undo = calls[0].kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":", 2)[2]

    handled, calls = _say("今月の支出")
    text = calls[0].args[0]
    assert "2027年1月の支出: 10,750円（3件）" in text and "光熱費: 8,000円" in text

    query = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(expenses.on_callback(query, undo))
    assert expenses.month_total(2027, 1) == 9800

    path = expenses.export_csv(2027, 1)
    with path.open(encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["日付", "内容", "金額", "分類", "支払い方法"]
    assert ["2027-01-12", "タクシー", "1800", "交通", "カード"] in rows
    assert len(rows) == 3


def test_monthly_summary_job_on_first_day(sent, monkeypatch):
    expenses.add({"day": date(2026, 12, 20), "item": "本", "amount": 1500, "category": "娯楽", "method": None})
    monkeypatch.setattr(RT, "clock", lambda: datetime(2027, 1, 1, 9, 0, tzinfo=JST))
    asyncio.run(expenses.monthly_summary())
    assert "2026年12月の支出: 1,500円" in sent[0]["text"]
    monkeypatch.setattr(RT, "clock", lambda: datetime(2027, 1, 2, 9, 0, tzinfo=JST))
    asyncio.run(expenses.monthly_summary())
    assert len(sent) == 1


# ── レシート ─────────────────────────────────

RECEIPT = ["ファミリーマート 渋谷店", "2027年01月12日 12:34", "おにぎり ¥150", "お茶 ¥140", "小計 ¥290", "合計 ¥313", "お預り ¥1,000"]


def test_parse_receipt():
    assert expenses.parse_receipt(RECEIPT) == {"item": "ファミリーマート 渋谷店", "amount": 313}
    assert expenses.parse_receipt(["店名", "ありがとうございました"]) is None


def test_receipt_photo_confirm_flow(tmp_path):
    RT.helper = SimpleNamespace(available=lambda: True, ocr=lambda path: RECEIPT)
    message = SimpleNamespace(reply_text=AsyncMock())
    assert asyncio.run(assistant.handle_photo(message, tmp_path / "r.jpg"))
    prompt = message.reply_text.call_args
    assert "313円" in prompt.args[0] and "記録しますか" in prompt.args[0]
    assert expenses.month_total(2027, 1) == 0  # 確認するまで記録しない

    query = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(expenses.on_callback(query, "receipt"))
    assert expenses.month_total(2027, 1) == 313
    assert "記録しました" in query.message.reply_text.call_args.args[0]


def test_receipt_cancel_and_without_helper(tmp_path):
    RT.helper = SimpleNamespace(available=lambda: True, ocr=lambda path: RECEIPT)
    asyncio.run(assistant.handle_photo(SimpleNamespace(reply_text=AsyncMock()), tmp_path / "r.jpg"))
    query = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(expenses.on_callback(query, "cancel"))
    assert expenses.month_total(2027, 1) == 0

    RT.helper = None
    message = SimpleNamespace(reply_text=AsyncMock())
    asyncio.run(assistant.handle_photo(message, tmp_path / "r.jpg"))
    assert "agent-helper" in message.reply_text.call_args.args[0]


def test_helper_ocr_passes_path(monkeypatch):
    from secretary import helper
    calls = []
    monkeypatch.setattr(helper, "run_command", lambda args, timeout: calls.append(args) or SimpleNamespace(stdout='{"lines": ["a", "b"]}'))
    assert helper.ocr("/tmp/x.jpg") == ["a", "b"]
    assert calls[0][1:] == ["ocr", "--image", "/tmp/x.jpg"]


# ── main.py の写真の受け付け ─────────────────────

def test_main_photo_is_passed_and_deleted(monkeypatch):
    import main
    seen = {}

    async def download(path):
        Path(path).write_bytes(b"jpg")
        seen["path"] = Path(path)

    async def fake_handle_photo(message, path):
        seen["exists"] = Path(path).exists()
        return True

    monkeypatch.setattr(main.assistant, "handle_photo", fake_handle_photo)
    photo = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=download))))
    update = SimpleNamespace(message=SimpleNamespace(photo=[photo], reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))
    asyncio.run(main.process_photo(update))
    assert seen["exists"] and not seen["path"].exists()


def test_main_photo_not_handled_replies(monkeypatch):
    import main
    monkeypatch.setattr(main.assistant, "handle_photo", AsyncMock(return_value=False))
    photo = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock())))
    update = SimpleNamespace(message=SimpleNamespace(photo=[photo], reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))
    asyncio.run(main.process_photo(update))
    assert "レシート" in update.message.reply_text.call_args.args[0]


def test_photo_handler_registered(monkeypatch):
    import main
    from telegram.ext import MessageHandler
    monkeypatch.setattr(main, "TOKEN", "123:abc")
    app = main.build_application()
    assert any(isinstance(h, MessageHandler) and h.callback is main.receive_photo for h in app.handlers[0])
