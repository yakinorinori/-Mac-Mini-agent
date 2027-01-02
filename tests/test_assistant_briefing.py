"""朝のブリーフィングの追加項目（天気、未読メール、タスク）と振り返りのテスト。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import assistant
from agent.process import CommandError
from assistant import mail, weather
from assistant.features import briefing
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 10, 7, 0, tzinfo=JST)  # 日曜
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


def _message():
    return SimpleNamespace(reply_text=AsyncMock())


def _say(text):
    message = _message()
    handled = asyncio.run(assistant.handle(message, text))
    return handled, [c.args[0] for c in message.reply_text.call_args_list], message


FORECAST = {"daily": {"weather_code": [61], "temperature_2m_max": [9.6], "temperature_2m_min": [2.2],
                      "precipitation_probability_max": [70]}}


# ── 天気 ───────────────────────────────────

def test_geocode_and_forecast():
    calls = []

    def fetch(url, params):
        calls.append((url, params))
        if url == weather.GEOCODE_URL:
            return {"results": [{"name": "世田谷区", "admin1": "東京都", "latitude": 35.64, "longitude": 139.65}]}
        return FORECAST

    place = weather.geocode("世田谷区", fetch=fetch)
    assert place == {"name": "東京都、世田谷区", "latitude": 35.64, "longitude": 139.65}

    value = weather.forecast(35.64, 139.65, TODAY, fetch=fetch)
    assert value == {"code": 61, "max": 9.6, "min": 2.2, "rain": 70}
    # 送るのは緯度・経度と日付だけ
    assert set(calls[1][1]) == {"latitude", "longitude", "timezone", "daily", "start_date", "end_date"}

    text = weather.describe("世田谷区", value)
    assert "小雨" in text and "最高10℃" in text and "降水確率70%" in text and "傘" in text


def test_geocode_not_found():
    with pytest.raises(weather.WeatherError):
        weather.geocode("存在しない地名", fetch=lambda u, p: {"results": []})


def test_weather_command_and_text(monkeypatch):
    monkeypatch.setattr(weather, "fetch_json", lambda url, params: (
        {"results": [{"name": "世田谷区", "admin1": "東京都", "latitude": 35.6, "longitude": 139.6}]}
        if url == weather.GEOCODE_URL else FORECAST))

    handled, replies, _ = _say("今日の天気")
    assert "未設定" in replies[0]

    update = SimpleNamespace(message=_message())
    asyncio.run(briefing.cmd_weather(update, SimpleNamespace(args=["世田谷区"])))
    assert "東京都、世田谷区" in update.message.reply_text.call_args.args[0]

    handled, replies, _ = _say("明日の天気は？")
    assert handled and "小雨" in replies[0]


# ── 未読メール ───────────────────────────────

def test_unread_mail_is_read_with_arguments():
    calls = []

    def run(args, timeout):
        calls.append(args)
        return SimpleNamespace(stdout="12\nbank@example.com\t【重要】お支払い期限のお知らせ\nnews@example.com\tセール開催中\n")

    total, messages = mail.unread(max_messages=5, run=run)
    assert total == 12 and messages[0]["subject"] == "【重要】お支払い期限のお知らせ"
    assert calls[0][0] == "osascript" and calls[0][-1] == "5"


def test_unread_mail_error():
    def run(args, timeout):
        raise CommandError("osascript が失敗しました: 許可されていません")
    with pytest.raises(mail.MailError):
        mail.unread(run=run)


def test_mail_summary_uses_local_llm(monkeypatch):
    prompts = []
    monkeypatch.setattr(mail.llm, "ask_text", lambda prompt: prompts.append(prompt) or "・支払い期限の連絡あり\n・その他: セール")
    text = mail.summarize(2, [{"sender": "bank", "subject": "支払い期限"}, {"sender": "shop", "subject": "セール"}])
    assert text.startswith("📬 未読メール 2件") and "支払い期限の連絡あり" in text
    assert "支払い期限" in prompts[0]


def test_mail_summary_without_llm_lists_subjects(monkeypatch):
    def broken(prompt):
        raise mail.llm.LLMError("x")
    monkeypatch.setattr(mail.llm, "ask_text", broken)
    messages = [{"sender": f"s{i}", "subject": f"件名{i}"} for i in range(7)]
    text = mail.summarize(7, messages)
    assert "件名0" in text and "ほか2件" in text


def test_no_unread():
    assert "ありません" in mail.summarize(0, [])


# ── ブリーフィングへの追加 ──────────────────────

def test_briefing_sections_include_weather_mail_tasks(monkeypatch):
    RT.db.set("weather_location", "世田谷区|35.6|139.6")
    RT.db.set("mail_brief", "on")
    monkeypatch.setattr(weather, "fetch_json", lambda url, params: FORECAST)
    monkeypatch.setattr(mail, "unread", lambda: (1, [{"sender": "a", "subject": "b"}]))
    monkeypatch.setattr(mail, "summarize", lambda total, messages: "📬 未読メール 1件\n・b")
    RT.db.add_task("期限切れ", TODAY - timedelta(days=2))
    RT.db.add_task("今日まで", TODAY)
    RT.db.add_task("来週", TODAY + timedelta(days=7))

    sections = asyncio.run(assistant.briefing_sections(TODAY))
    text = "\n".join(sections)
    assert "小雨" in text and "未読メール 1件" in text
    assert "期限切れ" in text and "今日まで" in text and "来週" not in text


def test_mail_is_off_by_default_and_not_for_other_days(monkeypatch):
    called = []
    monkeypatch.setattr(mail, "unread", lambda: called.append(1) or (0, []))
    asyncio.run(assistant.briefing_sections(TODAY))
    RT.db.set("mail_brief", "on")
    asyncio.run(assistant.briefing_sections(TODAY + timedelta(days=1)))
    assert called == []


def test_briefing_survives_weather_error(monkeypatch):
    RT.db.set("weather_location", "x|1|2")

    def broken(url, params):
        raise weather.WeatherError("天気の取得に失敗しました（ConnectError）")

    monkeypatch.setattr(weather, "fetch_json", broken)
    sections = asyncio.run(assistant.briefing_sections(TODAY))
    assert any("失敗" in s for s in sections)


def test_main_briefing_appends_sections(monkeypatch):
    import main
    monkeypatch.setattr(main.sec_helper, "available", lambda: False)
    RT.db.add_task("今日まで", datetime.now().date())
    message = _message()
    asyncio.run(main.send_briefing(message, datetime.now().date()))
    text = message.reply_text.call_args.args[0]
    assert "未導入" in text and "今日まで" in text


# ── 振り返り ─────────────────────────────────

def _finish(task_id, when):
    RT.db.set_status(task_id, "done")
    RT.db.execute("UPDATE tasks SET done_at = ? WHERE id = ?", (when.timestamp(), task_id))


def test_daily_review():
    done_id = RT.db.add_task("請求書の返信")
    _finish(done_id, NOW - timedelta(hours=1))
    RT.db.add_task("明日の資料", TODAY + timedelta(days=1))
    RT.db.add_task("遅れている作業", TODAY - timedelta(days=1))
    RT.helper = SimpleNamespace(available=lambda: True, events=lambda s, e: [
        {"title": "歯医者", "start": "2027-01-11T10:00:00+09:00", "end": "2027-01-11T11:00:00+09:00", "all_day": False}])

    handled, replies, _ = _say("今日の振り返り")

    text = replies[0]
    assert "完了したタスク（1件）" in text and "請求書の返信" in text
    assert "遅れている作業" in text
    assert "1/11 10:00 歯医者" in text and "期限: 明日の資料" in text


def test_weekly_review_and_carry_over():
    done_id = RT.db.add_task("今週やった")
    _finish(done_id, NOW - timedelta(days=2))
    old_id = RT.db.add_task("先週の残り", TODAY - timedelta(days=3))
    RT.db.add_task("来週水曜まで", TODAY + timedelta(days=3))
    RT.db.add_task("期限なし")

    handled, replies, message = _say("今週の振り返り")
    text = replies[0]
    assert "今週やった" in text and "先週の残り" in text and "来週水曜まで" in text
    assert "期限のないタスクが1件" in text
    markup = message.reply_text.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "as:briefing:postpone"

    query = SimpleNamespace(message=_message())
    asyncio.run(briefing.on_callback(query, "postpone"))
    assert RT.db.task(old_id)["due"] == "2027-01-11"
    assert "1件の期限" in query.message.reply_text.call_args.args[0]


def test_review_jobs_are_scheduled():
    jobs = {job.name: job for job in assistant.all_jobs()}
    assert jobs["daily_review"].default == "21:00"
    assert jobs["weekly_review"].weekday == 6


def test_weekly_review_job_sends_with_button():
    sent = []
    RT.owner = lambda: 111
    RT.bot = SimpleNamespace(send_message=AsyncMock(side_effect=lambda **kw: sent.append(kw)))
    RT.db.add_task("遅れ", TODAY - timedelta(days=1))
    asyncio.run(briefing.weekly_review())
    assert sent[0]["reply_markup"] is not None


def test_mailbrief_command():
    update = SimpleNamespace(message=_message())
    asyncio.run(briefing.cmd_mailbrief(update, SimpleNamespace(args=["on"])))
    assert RT.db.get("mail_brief") == "on"
    asyncio.run(briefing.cmd_mailbrief(update, SimpleNamespace(args=[])))
    assert "オン" in update.message.reply_text.call_args.args[0]
