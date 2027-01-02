"""音声でボタンを選ぶ機能のテスト。承認が必要な操作（カレンダー登録など）は音声では押さないことを確かめる。"""
import asyncio
import json
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import assistant
from assistant import choices
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 4, 10, 0, tzinfo=JST)  # 月曜


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


class FakeHelper:
    def __init__(self):
        self.added = []

    def available(self):
        return True

    def events(self, start, end):
        return []

    def add_event(self, **kwargs):
        self.added.append(kwargs)
        return {"calendar": "仕事"}


def _message():
    return SimpleNamespace(reply_text=AsyncMock())


def _say(text, voice=False):
    message = _message()
    if voice:
        text = assistant.normalize_spoken(text)
        if asyncio.run(assistant.voice_choice(message, text)):
            return True, message.reply_text.call_args_list
        assistant.forget_choices()
    handled = asyncio.run(assistant.handle(message, text))
    return handled, message.reply_text.call_args_list


def _options():
    return choices.current()


# ── 言葉からボタンを選ぶ ─────────────────────────

OPTIONS = [
    {"label": "✅ 記録", "data": "as:expenses:receipt", "safe": True},
    {"label": "🚫 やめる", "data": "as:expenses:cancel", "safe": True},
]


@pytest.mark.parametrize("spoken, data", [
    ("1つ目で", "as:expenses:receipt"), ("一つ目", "as:expenses:receipt"), ("2番目", "as:expenses:cancel"),
    ("最初の", "as:expenses:receipt"), ("最後ので", "as:expenses:cancel"),
    ("はい", "as:expenses:receipt"), ("うん それで", "as:expenses:receipt"), ("お願いします", "as:expenses:receipt"),
    ("やめて", "as:expenses:cancel"), ("キャンセル", "as:expenses:cancel"),
    ("記録して", "as:expenses:receipt"), ("やめる", "as:expenses:cancel"),
])
def test_pick(spoken, data):
    assert choices.pick(spoken, OPTIONS)["data"] == data


@pytest.mark.parametrize("spoken", ["3つ目", "今日の天気", "タスク", "", "あ"])
def test_pick_nothing(spoken):
    assert choices.pick(spoken, OPTIONS) is None


def test_pick_by_label_conjugation_and_part():
    options = [{"label": "↩️ 取り消す", "data": "as:tasks:undo:1", "safe": True},
               {"label": "🙇 もっと丁寧に", "data": "as:drafts:polite", "safe": True},
               {"label": "🔄 作り直す", "data": "as:drafts:retry", "safe": True}]
    assert choices.pick("取り消して", options)["data"] == "as:tasks:undo:1"
    assert choices.pick("丁寧にして", options)["data"] == "as:drafts:polite"
    assert choices.pick("作り直して", options)["data"] == "as:drafts:retry"
    # 普通の依頼の一部に言葉があっても選ばない
    assert choices.pick("このURLを取り消して", options) is None


def test_yes_is_ambiguous_without_single_check_button():
    options = [{"label": "📌 保存", "data": "as:news:save:1", "safe": True},
               {"label": "📌 保存", "data": "as:news:save:2", "safe": True}]
    assert choices.pick("はい", options) is None
    assert choices.pick("保存して", options) is None  # 同じ文字のボタンが2つ
    assert choices.pick("2つ目", options)["data"] == "as:news:save:2"


def test_remember_marks_safe_and_unsafe():
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("📅 1月4日 12:00", callback_data="as:timeblock:pick:ab:0"),
                                    InlineKeyboardButton("📅 時間を確保", callback_data="as:timeblock:task:3"),
                                    InlineKeyboardButton("外", callback_data="sec:x:train")]])
    choices.remember(markup)
    options = _options()
    assert [(o["data"], o["safe"]) for o in options] == [("as:timeblock:pick:ab:0", False), ("as:timeblock:task:3", True)]


def test_choices_expire():
    choices.remember(InlineKeyboardMarkup([[InlineKeyboardButton("↩️ 取り消す", callback_data="as:tasks:undo:1")]]))
    data = json.loads(RT.db.get(choices.KEY))
    data["at"] = time.time() - choices.TTL_SECONDS - 1
    RT.db.set(choices.KEY, json.dumps(data))
    assert _options() == []


# ── 会話の流れ ───────────────────────────────

def test_undo_task_by_voice():
    _say("金曜までに企画書を書かなきゃ")
    assert len(RT.db.open_tasks()) == 1
    handled, calls = _say("えーと、取り消してください", voice=True)
    assert handled and calls[0].args[0].startswith("🔘 「取り消す」を選びました。")
    assert "取り消しました" in calls[0].args[0]
    assert RT.db.open_tasks() == []
    # 使った選択は忘れる
    assert _options() == []


def test_expense_undo_by_number():
    _say("ランチ 950円")
    handled, calls = _say("1つ目で", voice=True)
    assert handled and "取り消しました" in calls[-1].args[0]


def test_new_request_forgets_previous_buttons():
    _say("金曜までに企画書を書かなきゃ")
    # 別の依頼（ボタンを出さない）を受けた
    assistant.forget_choices()
    handled, calls = _say("取り消して", voice=True)
    # 選べる候補がないので、ほかの処理へ回す（「取り消して」は選ぶ言い方の決まり文句ではない）
    assert len(RT.db.open_tasks()) == 1
    handled, calls = _say("はい", voice=True)
    assert handled and "音声で選べる候補がありません" in calls[-1].args[0]


def test_calendar_pick_is_button_only(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    task_id = RT.db.add_task("資料確認", date(2027, 1, 6), 2, 60)
    _say(f"{task_id}番を予定に入れて")
    handled, calls = _say("1つ目で", voice=True)
    assert handled and "ボタンで押してください" in calls[-1].args[0]
    handled, calls = _say("はい", voice=True)
    assert handled and helper.added == []


def test_time_button_by_voice_only_shows_candidates(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(RT, "helper", helper)
    _say("水曜までに資料確認しなきゃ")
    handled, calls = _say("時間を確保して", voice=True)
    assert handled and "入れる枠を選んで" in calls[-1].args[0]
    assert helper.added == []
    # 出てきた候補（カレンダー登録）は音声では押せない
    assert all(not o["safe"] for o in _options())


def test_checklist_toggle_by_voice():
    _say("チェックリスト 旅行の持ち物: 充電器、財布")
    handled, calls = _say("財布", voice=True)
    assert handled and "✅ 財布" in json.dumps(
        [b.text for row in calls[-1].kwargs["reply_markup"].inline_keyboard for b in row], ensure_ascii=False)
    # 書き換えたリストのボタンも続けて選べる
    handled, calls = _say("1つ目", voice=True)
    texts = [b.text for row in calls[-1].kwargs["reply_markup"].inline_keyboard for b in row]
    assert "✅ 充電器" in texts and "✅ 財布" in texts


def test_routine_notification_ack_by_voice(monkeypatch):
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(RT, "bot", SimpleNamespace(send_message=send_message))
    monkeypatch.setattr(RT, "owner", lambda: 111)
    _say("毎日10時に薬を飲むをリマインドして")
    asyncio.run(assistant.run_ticks(NOW))
    assert sent and "薬を飲む" in sent[0]["text"]
    handled, calls = _say("やった", voice=True)
    assert handled and "おつかれさま" in calls[-1].args[0]


def test_drafts_adjust_by_voice(monkeypatch):
    from assistant import llm
    answers = iter(["一つ目の案です。", "短い案です。"])
    monkeypatch.setattr(llm, "ask_text", lambda prompt, model=None, temperature=0.3: next(answers))
    _say("返信案 丁寧めに断る\n来週の飲み会に参加できますか？")
    handled, calls = _say("短くして", voice=True)
    assert handled and "短い案です" in calls[-1].args[0]


def test_dispatch_error_is_reported(monkeypatch):
    from assistant.features import tasks
    monkeypatch.setattr(tasks.FEATURE, "on_callback", AsyncMock(side_effect=RuntimeError("x")))
    _say("金曜までに企画書を書かなきゃ")
    handled, calls = _say("取り消して", voice=True)
    assert handled and "エラー" in calls[-1].args[0]


def test_typed_button_press_still_works_and_records():
    _say("チェックリスト 旅行の持ち物: 充電器、財布")
    list_id = json.loads(RT.db.get(choices.KEY))["options"][0]["data"].split(":")[3]
    query = SimpleNamespace(data=f"as:routines:chk:{list_id}:0", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            edit_message_reply_markup=AsyncMock(), message=_message())
    asyncio.run(assistant.on_callback(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=111)), None))
    query.edit_message_text.assert_awaited()
    assert _options()[0]["label"].startswith("✅")


# ── main.py とのつなぎ目 ────────────────────────

def _update():
    return SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))


def test_main_voice_choice_before_everything(monkeypatch):
    import main
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.agent, "plan", MagicMock(side_effect=AssertionError("LLMへ回さない")))
    update = _update()
    asyncio.run(main.handle_text(update, "金曜までに企画書を書かなきゃ"))
    asyncio.run(main.handle_text(update, "取り消してください", from_voice=True))
    assert RT.db.open_tasks() == []


def test_main_typed_request_forgets_choices(monkeypatch):
    import main
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.agent, "plan", MagicMock(return_value=None))
    update = _update()
    asyncio.run(main.handle_text(update, "金曜までに企画書を書かなきゃ"))
    assert _options()
    asyncio.run(main.handle_text(update, "画面ちょうだい"))
    assert _options() == []


def test_main_yes_after_secretary_proposal_is_not_sent_to_llm(monkeypatch):
    import main
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.agent, "plan", MagicMock(side_effect=AssertionError("LLMへ回さない")))
    update = _update()
    asyncio.run(main.handle_text(update, "はい", from_voice=True))
    assert "ボタンで選んでください" in update.message.reply_text.call_args.args[0]
