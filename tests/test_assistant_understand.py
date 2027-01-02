"""読めなかった音声の依頼をローカルLLMで言い換える機能のテスト。LLMはモックする。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import assistant
from assistant import interpret as understand, llm
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 4, 10, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "planner", object())


@pytest.fixture
def answer(monkeypatch):
    """LLMの答えを決める。呼ばれたプロンプトを記録する。"""
    state = {"value": None, "prompts": []}

    def ask_json(prompt, model=None):
        state["prompts"].append(prompt)
        if isinstance(state["value"], Exception):
            raise state["value"]
        return state["value"]

    monkeypatch.setattr(llm, "ask_json", ask_json)
    return state


def _understand(text):
    message = SimpleNamespace(reply_text=AsyncMock())
    handled = asyncio.run(assistant.understand(message, text))
    return handled, message.reply_text.call_args_list


# ── LLMを呼ぶかどうか ──────────────────────────

@pytest.mark.parametrize("text", ["企画書のやつ片付いたよ", "さっきコンビニで1500円くらい使っちゃった", "洗濯物のことを毎週知らせて"])
def test_worth_asking(text):
    assert understand.worth_asking(text)


@pytest.mark.parametrize("text", ["画面ちょうだい", "Safariを開いて", "https://example.com を要約", "田中さん@example.com にメールして", ""])
def test_not_worth_asking(text):
    assert not understand.worth_asking(text)


def test_other_requests_do_not_call_llm(answer):
    handled, _ = _understand("画面ちょうだい")
    assert handled is False and answer["prompts"] == []


def test_disabled_by_setting_or_without_llm(answer, monkeypatch):
    RT.db.set(understand.SETTING, "off")
    assert _understand("企画書のやつ片付いたよ")[0] is False
    RT.db.set(understand.SETTING, "on")
    monkeypatch.setattr(RT, "planner", None)
    assert _understand("企画書のやつ片付いたよ")[0] is False
    assert answer["prompts"] == []


# ── 言い換えの確認 ────────────────────────────

def test_check_rejects_invented_numbers():
    tasks = [{"id": 3, "title": "企画書"}]
    assert understand.check("コンビニ 1500円", "コンビニで1500円くらい", tasks) == "コンビニ 1500円"
    assert understand.check("コンビニ 2000円", "コンビニでけっこう使った", tasks) is None
    assert understand.check("3番終わった", "企画書のやつ片付いた", tasks) == "3番終わった"
    assert understand.check("4番終わった", "企画書のやつ片付いた", tasks) is None
    assert understand.check("毎日8時に薬をリマインドして", "毎日薬を知らせて", tasks) is None


@pytest.mark.parametrize("value", [None, 5, "", "https://example.com を保存", "返信案 断る", "一行目\n二行目", "あ" * 300])
def test_check_rejects_bad_output(value):
    assert understand.check(value, "何か", []) is None


def test_check_rejects_unchanged_text():
    assert understand.check("タスク見せろ", "タスク見せろ", []) is None


def test_prompt_lists_open_tasks_only():
    RT.db.add_task("企画書を書く", date(2027, 1, 8), 2, 60)
    done = RT.db.add_task("終わったもの", None, 2, None)
    from assistant import db as dbm
    RT.db.set_status(done, dbm.DONE)
    prompt = understand.build_prompt("企画書のやつ片付いた", RT.db.open_tasks())
    assert "1. 企画書を書く" in prompt and "終わったもの" not in prompt
    assert "依頼: 企画書のやつ片付いた" in prompt


# ── 言い換えて各機能へ ─────────────────────────

def test_done_by_paraphrase(answer):
    task_id = RT.db.add_task("企画書を書く", date(2027, 1, 8), 2, 60)
    answer["value"] = {"text": f"{task_id}番終わった"}
    handled, calls = _understand("企画書のやつ片付いたよ")
    assert handled
    text = calls[0].args[0]
    assert text.startswith(f"🧠 「{task_id}番終わった」と受け取りました。") and "完了: 企画書を書く" in text
    assert RT.db.open_tasks() == []


def test_expense_by_paraphrase_keeps_undo_button(answer):
    answer["value"] = {"text": "コンビニ 1500円"}
    handled, calls = _understand("さっきコンビニで1500円くらい使っちゃった")
    assert handled and "1,500円" in calls[0].args[0]
    assert calls[0].kwargs["reply_markup"] is not None  # 取り消しボタンはそのまま


def test_note_is_added_only_once(answer):
    answer["value"] = {"text": "今日の振り返り"}
    handled, calls = _understand("今日どうだったか振り返りたい")
    assert handled
    assert sum("受け取りました" in c.args[0] for c in calls) == 1


def test_null_and_llm_errors_fall_through(answer):
    answer["value"] = {"text": None}
    assert _understand("企画書のやつ片付いたよ")[0] is False
    answer["value"] = llm.LLMError("x")
    assert _understand("企画書のやつ片付いたよ")[0] is False
    answer["value"] = ["not", "dict"]
    assert _understand("企画書のやつ片付いたよ")[0] is False


def test_invented_amount_is_not_recorded(answer):
    answer["value"] = {"text": "コンビニ 3000円"}
    handled, calls = _understand("コンビニでけっこう使っちゃった")
    assert handled is False and calls == []


def test_rewrite_that_no_feature_reads_falls_through(answer):
    answer["value"] = {"text": "よく分からないこと"}
    handled, calls = _understand("なんか忘れてる気がする")
    assert handled is False and calls == []


# ── main.py とのつなぎ目 ────────────────────────

def _update():
    return SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))


def test_main_uses_understand_for_voice_before_planner(monkeypatch):
    import main
    order = []

    async def fake_understand(message, text, **kwargs):
        order.append(("understand", text))
        return True

    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.assistant, "understand", fake_understand)
    monkeypatch.setattr(main, "handle_secretary", AsyncMock(return_value=False))
    monkeypatch.setattr(main.agent, "plan", MagicMock(side_effect=AssertionError("LLMの計画へ回さない")))
    asyncio.run(main.handle_text(_update(), "えーと、企画書のやつ片付いたよ", from_voice=True))
    assert order == [("understand", "企画書のやつ片付いたよ")]


def test_main_skips_understand_for_typed_text(monkeypatch):
    import main
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.assistant, "understand", AsyncMock(side_effect=AssertionError("文字の依頼には使わない")))
    monkeypatch.setattr(main, "handle_secretary", AsyncMock(return_value=False))
    monkeypatch.setattr(main.agent, "plan", MagicMock(return_value=None))
    asyncio.run(main.handle_text(_update(), "企画書のやつ片付いたよ"))
    main.agent.plan.assert_called_once()


def test_main_falls_back_to_planner_when_not_understood(monkeypatch):
    import main
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.assistant, "understand", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "handle_secretary", AsyncMock(return_value=False))
    monkeypatch.setattr(main.agent, "plan", MagicMock(return_value=None))
    asyncio.run(main.handle_text(_update(), "企画書のやつ片付いたよ", from_voice=True))
    main.agent.plan.assert_called_once()


def test_understand_command():
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(assistant.cmd_understand(update, SimpleNamespace(args=["off"])))
    assert RT.db.get(understand.SETTING) == "off" and "オフ" in update.message.reply_text.call_args.args[0]
    asyncio.run(assistant.cmd_understand(update, SimpleNamespace(args=[])))
    assert "オフ" in update.message.reply_text.call_args.args[0]
    asyncio.run(assistant.cmd_understand(update, SimpleNamespace(args=["on"])))
    assert "オン" in update.message.reply_text.call_args.args[0]
