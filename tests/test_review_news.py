"""振り返りの一言（ローカルLLM）と、ニュースの好みの学習のテスト。LLMと外部の取得はモックする。"""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import assistant
from assistant import llm, notes
from assistant.features import briefing, news
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 4, 21, 0, tzinfo=JST)  # 月曜の夜


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


# ── 振り返りの一言 ─────────────────────────────

@pytest.fixture
def comment(monkeypatch):
    prompts = []

    def ask_text(prompt, model=None, temperature=0.3):
        prompts.append(prompt)
        return "「今日は2件片付きました、明日は企画書から始めましょう。」\n余計な2行目"

    monkeypatch.setattr(llm, "ask_text", ask_text)
    return prompts


def test_daily_review_has_comment(comment):
    task_id = RT.db.add_task("請求書を送る", None, 2, None)
    from assistant import db as dbm
    RT.db.set_status(task_id, dbm.DONE)
    RT.db.execute("UPDATE tasks SET done_at = ? WHERE id = ?", (NOW.timestamp() - 3600, task_id))
    text, _ = asyncio.run(briefing.daily_review_text())
    assert text.rstrip().endswith("💬 今日は2件片付きました、明日は企画書から始めましょう。")
    assert "余計な2行目" not in text
    assert "請求書を送る" in comment[0] and "期間: 今日" in comment[0]


def test_weekly_review_has_comment(comment):
    text, _ = asyncio.run(briefing.weekly_review_text())
    assert "💬 " in text and "期間: 今週" in comment[0]


def test_comment_can_be_turned_off(comment):
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(briefing.cmd_reviewcomment(update, SimpleNamespace(args=["off"])))
    text, _ = asyncio.run(briefing.daily_review_text())
    assert "💬" not in text and comment == []
    assert "オフ" in update.message.reply_text.call_args.args[0]


def test_comment_skipped_when_llm_fails(monkeypatch):
    def broken(prompt, model=None, temperature=0.3):
        raise llm.LLMError("x")
    monkeypatch.setattr(llm, "ask_text", broken)
    text, _ = asyncio.run(briefing.daily_review_text())
    assert "💬" not in text and "振り返り" in text


def test_comment_is_trimmed(monkeypatch):
    monkeypatch.setattr(llm, "ask_text", lambda prompt, model=None, temperature=0.3: "あ" * 200)
    assert len(briefing.review_comment("今日", [], [])) == len("💬 ") + briefing.COMMENT_MAX


# ── ニュースの好み ─────────────────────────────

def _item(i, title):
    return {"id": f"x{i}", "title": title, "source": "arXiv", "url": f"https://example.com/{i}", "text": "本文"}


def test_words():
    assert news.words("Efficient LLM Agents with Tool Use") == {"efficient", "llm", "agents", "tool", "use"}
    assert {"エージェント", "強化学習"} <= news.words("エージェントの強化学習について")
    assert "the" not in news.words("The Model")


def test_collect_ranks_by_learned_likes():
    news.ensure()
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('AI')")
    news.learn(_item(0, "Robotics foundation models"), 1)
    news.learn(_item(0, "Crypto trading bots"), -1)
    items = [_item(1, "Crypto trading with AI"), _item(2, "Cooking recipes"), _item(3, "Robotics for AI")]
    fresh, errors = news.collect({"src": lambda k: items})
    assert [i["title"] for _, i in fresh] == ["Robotics for AI", "Cooking recipes", "Crypto trading with AI"]


def test_collect_keeps_order_without_likes():
    news.ensure()
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('AI')")
    items = [_item(i, f"Paper {i} title") for i in range(20)]
    fresh, _ = news.collect({"src": lambda k: items})
    assert [i["id"] for _, i in fresh] == [f"x{i}" for i in range(news.MAX_ITEMS)]


def _press(payload):
    query = SimpleNamespace(data=f"as:news:{payload}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(assistant.on_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=111)), None))
    return query.message.reply_text.call_args.args[0]


def test_save_and_skip_buttons_learn(monkeypatch):
    news.ensure()
    saved = news.record(_item(1, "Robotics foundation models"), "・要点")
    skipped = news.record(_item(2, "Crypto trading bots"), "・要点")
    assert "保存しました" in _press(f"save:{saved}")
    assert "後回し" in _press(f"skip:{skipped}")
    likes = {r["word"]: r["weight"] for r in RT.db.rows("SELECT * FROM news_likes")}
    assert likes["robotics"] == 1 and likes["crypto"] == -1


def test_digest_marks_liked_items_and_has_skip_button(monkeypatch):
    news.ensure()
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('AI')")
    news.learn(_item(0, "Robotics foundation models"), 1)
    monkeypatch.setattr(news, "collect", lambda: ([("AI", _item(5, "Robotics benchmark")), ("AI", _item(6, "Other"))], []))
    monkeypatch.setattr(news, "summarize_item", lambda item: "・要点")
    sent = []

    async def send(text, markup):
        sent.append((text, markup))

    asyncio.run(news.digest(send))
    assert sent[1][0].startswith("⭐ 【arXiv｜AI】Robotics benchmark")
    assert not sent[2][0].startswith("⭐")
    assert [b.text for b in sent[1][1].inline_keyboard[0]] == ["📌 保存", "🙅 興味なし"]


def test_like_words_are_capped():
    for i in range(news.MAX_LIKE_WORDS + 50):
        news.learn({"title": f"word{i:04d}x"}, 1 + i / 1000)
    rows = RT.db.rows("SELECT COUNT(*) AS n FROM news_likes")
    assert rows[0]["n"] == news.MAX_LIKE_WORDS


def test_newslikes_command():
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(news.cmd_newslikes(update, SimpleNamespace(args=[])))
    assert "まだ" in update.message.reply_text.call_args.args[0]
    news.learn({"title": "Robotics foundation"}, 1)
    news.learn({"title": "Crypto"}, -1)
    asyncio.run(news.cmd_newslikes(update, SimpleNamespace(args=[])))
    text = update.message.reply_text.call_args.args[0]
    assert "⭐ 優先: " in text and "robotics" in text and "🙅 後回し: crypto" in text
    asyncio.run(news.cmd_newslikes(update, SimpleNamespace(args=["reset"])))
    assert RT.db.rows("SELECT * FROM news_likes") == []


def test_skip_by_voice(monkeypatch):
    news.ensure()
    item_id = news.record(_item(1, "Crypto trading bots"), "・要点")
    from assistant import choices
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    choices.remember(InlineKeyboardMarkup([[InlineKeyboardButton("📌 保存", callback_data=f"as:news:save:{item_id}"),
                                            InlineKeyboardButton("🙅 興味なし", callback_data=f"as:news:skip:{item_id}")]]))
    message = SimpleNamespace(reply_text=AsyncMock())
    assert asyncio.run(assistant.voice_choice(message, "興味なし"))
    assert RT.db.rows("SELECT weight FROM news_likes WHERE word = 'crypto'")[0]["weight"] == -1
