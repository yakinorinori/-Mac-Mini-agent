"""返信の下書きと事前ブリーフのテスト。LLMとカレンダーはモックする。"""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import assistant
from assistant import llm, notes
from assistant.features import drafts, prebrief
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 6, 9, 45, tzinfo=JST)  # 水曜


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))
    prebrief._cache.update(at=None, events=[])


@pytest.fixture
def prompts(monkeypatch):
    seen = []
    monkeypatch.setattr(llm, "ask_text", lambda prompt, model=None, temperature=0.3: seen.append(prompt) or "お誘いありがとうございます。")
    return seen


def _say(text):
    message = SimpleNamespace(reply_text=AsyncMock())
    handled = asyncio.run(assistant.handle(message, text))
    return handled, message.reply_text.call_args_list, message


def _event(title, start, minutes=60, **extra):
    return {"title": title, "start": start.isoformat(), "end": (start + timedelta(minutes=minutes)).isoformat(),
            "all_day": False, **extra}


# ── 返信の下書き ─────────────────────────────

def test_draft_in_one_message(prompts):
    handled, calls, _ = _say("返信案 丁寧めに断る\n来週の飲み会に参加できますか？")
    assert handled
    assert "丁寧めに断る" in prompts[0] and "来週の飲み会" in prompts[0]
    last = calls[-1]
    assert "✉️ 返信案" in last.args[0] and "お誘いありがとうございます" in last.args[0]
    assert last.kwargs["reply_markup"] is not None


def test_draft_in_two_messages(prompts):
    handled, calls, _ = _say("返信案を考えて")
    assert "次のメッセージ" in calls[-1].args[0]
    handled, calls, _ = _say("お世話になっております。見積もりの件でご相談です。")
    assert handled and "見積もりの件" in prompts[0]
    # 受け取った後は通常に戻る
    assert RT.db.get("draft_pending") is None


def test_expired_pending_is_ignored(prompts, monkeypatch):
    _say("返信案")
    data = json.loads(RT.db.get("draft_pending"))
    data["at"] -= drafts.PENDING_SECONDS + 1
    RT.db.set("draft_pending", json.dumps(data))
    handled, _, _ = _say("Safariを開いて")
    assert handled is False and prompts == []


def test_schedule_request_uses_free_slots(prompts):
    busy = [_event("会議", datetime(2027, 1, 7, 10, 0, tzinfo=JST), 120)]
    RT.helper = SimpleNamespace(available=lambda: True, events=lambda s, e: busy)
    _say("返信案 日程候補を3つ出す\n打ち合わせの日程をいただけますか")
    prompt = prompts[0]
    # 木曜は10〜12時が埋まっているので12:00から。土日は飛ばす
    assert "1月7日（木） 12:00〜13:00" in prompt
    assert "1月8日（金） 10:00〜11:00" in prompt
    assert "1月11日（月） 10:00〜11:00" in prompt
    assert "土" not in prompt.split("空き時間を使ってください")[1].split("受け取った文章")[0]


def test_adjust_buttons_reuse_context(prompts):
    _say("返信案 承諾する\n明日の件お願いできますか")
    query = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(drafts.on_callback(query, "short"))
    assert "半分くらいの長さ" in prompts[-1] and "前回の下書き" in prompts[-1] and "明日の件" in prompts[-1]


def test_draft_llm_error(monkeypatch):
    def broken(prompt, model=None, temperature=0.3):
        raise llm.LLMError("ローカルLLMの呼び出しに失敗しました（ConnectError）")
    monkeypatch.setattr(llm, "ask_text", broken)
    _, calls, _ = _say("返信案 断る\n本文")
    assert "失敗" in calls[-1].args[0]


def test_free_slots_skip_all_day_and_weekends():
    events = [{"title": "休み", "start": "2027-01-08T00:00:00+09:00", "end": "2027-01-09T00:00:00+09:00", "all_day": True}]
    slots = drafts.free_slots(events, date(2027, 1, 8), tz=JST)  # 金曜から
    assert [s.date() for s, _ in slots] == [date(2027, 1, 8), date(2027, 1, 11), date(2027, 1, 12)]


# ── 事前ブリーフ ─────────────────────────────

def test_keywords():
    assert prebrief.keywords("田中さんとの定例MTG") == ["田中さんとの定例MTG", "田中さん", "定例MTG"]


def _helper(upcoming, past=()):
    def events(start, end):
        return list(past) if end <= NOW else list(upcoming)
    return SimpleNamespace(available=lambda: True, events=events)


def test_prebrief_sends_related_info_once(monkeypatch):
    sent = []
    RT.owner = lambda: 111
    RT.bot = SimpleNamespace(send_message=AsyncMock(side_effect=lambda **kw: sent.append(kw["text"])))
    start = NOW + timedelta(minutes=12)
    upcoming = [_event("田中さんとの定例MTG", start, location="会議室A", notes="移動: 電車（約20分）。9:20に出発。")]
    past = [_event("田中さんとの定例MTG", NOW - timedelta(days=7), notes="前回は予算の話")]
    RT.helper = _helper(upcoming, past)
    notes.save({"title": "定例MTGの議事録", "summary": ["予算は据え置き"], "tags": ["定例MTG"]}, "本文")
    RT.db.add_task("田中さんに資料を送る")

    asyncio.run(prebrief.tick(NOW))
    asyncio.run(prebrief.tick(NOW + timedelta(minutes=1)))

    assert len(sent) == 1
    text = sent[0]
    assert "12分後" in text and "田中さんとの定例MTG" in text and "会議室A" in text
    assert "電車（約20分）" in text
    assert "定例MTGの議事録: 予算は据え置き" in text
    assert "前回: 12月30日（水）" in text and "前回は予算の話" in text
    assert "田中さんに資料を送る" in text


def test_prebrief_ignores_far_and_all_day_events():
    sent = []
    RT.owner = lambda: 111
    RT.bot = SimpleNamespace(send_message=AsyncMock(side_effect=lambda **kw: sent.append(kw["text"])))
    RT.helper = _helper([
        _event("午後の会議", NOW + timedelta(hours=2)),
        {"title": "休み", "start": NOW.isoformat(), "end": (NOW + timedelta(days=1)).isoformat(), "all_day": True},
    ])
    asyncio.run(prebrief.tick(NOW))
    assert sent == []


def test_prebrief_off_and_without_helper():
    RT.helper = None
    asyncio.run(prebrief.tick(NOW))  # 例外にならない
    RT.db.set("prebrief_minutes", "off")
    assert prebrief.lead_minutes() is None


def test_prebrief_command():
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=message)
    asyncio.run(prebrief.cmd_prebrief(update, SimpleNamespace(args=["30"])))
    assert prebrief.lead_minutes() == 30
    asyncio.run(prebrief.cmd_prebrief(update, SimpleNamespace(args=["999"])))
    assert "5〜120分" in message.reply_text.call_args.args[0]


def test_tick_runs_once_per_minute(monkeypatch):
    calls = []

    async def fake_tick(now):
        calls.append(now)

    monkeypatch.setattr(prebrief.FEATURE, "tick", fake_tick)
    asyncio.run(assistant.run_ticks(NOW))
    asyncio.run(assistant.run_ticks(NOW + timedelta(seconds=20)))
    asyncio.run(assistant.run_ticks(NOW + timedelta(minutes=1)))
    assert len(calls) == 2
