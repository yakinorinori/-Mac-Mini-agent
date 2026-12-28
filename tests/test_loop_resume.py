"""承認の後に実行ループを続けるテスト（Ollama、macOSの操作、Telegram通信はモックする）。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from agent import loop
from agent.loop import Decision, Observation, run_loop
from agent.models import Plan, Step
from helpers import run_and_drain
from jobs import JobQueue
from store import plan_from_json, plan_to_json

USER = 111
OPEN = Step(tool="open_app", args={"name": "Notes"}, reason="開く")
SHOT = Step(tool="take_screenshot", reason="見る")
MAIL = Step(tool="mail_send", args={"to": "a@example.com", "subject": "件名", "body": "本文"}, reason="送る")


class Script:
    def __init__(self, *decisions):
        self.decisions = list(decisions)
        self.histories = []

    def __call__(self, history):
        self.histories.append(list(history))
        return self.decisions.pop(0)


async def _noop_step(*args):
    pass


# ── run_loop の続き ──────────────────────────────

def test_resumed_loop_counts_from_previous_steps():
    previous = [Observation(OPEN, None, "開きました"), Observation(MAIL, None, "送信しました")]
    seen = []

    async def on_step(index, step, value, error):
        seen.append(index)

    script = Script(Decision(step=SHOT), Decision(message="完了"))
    outcome = asyncio.run(run_loop(script, lambda s: "ok", lambda s: False, on_step, lambda: False, history=previous))

    assert outcome.status == loop.DONE
    assert seen == [3]
    assert outcome.executed == [SHOT]  # 続ける前の手は含まない
    assert len(script.histories[0]) == 2


def test_done_is_accepted_at_step_limit():
    previous = [Observation(Step(tool="open_app", args={"name": f"A{i}"}), None, "ok") for i in range(5)]
    outcome = asyncio.run(run_loop(Script(Decision(message="終わりました")), lambda s: "ok",
                                   lambda s: False, _noop_step, lambda: False, history=previous))
    assert outcome.status == loop.DONE


def test_step_beyond_limit_is_not_run():
    previous = [Observation(Step(tool="open_app", args={"name": f"A{i}"}), None, "ok") for i in range(5)]
    execute = MagicMock()
    outcome = asyncio.run(run_loop(Script(Decision(step=SHOT)), execute,
                                   lambda s: False, _noop_step, lambda: False, history=previous))
    assert outcome.status == loop.LIMIT
    execute.assert_not_called()


# ── 保存 ──────────────────────────────────────

def test_history_state_round_trip():
    history = [Observation(OPEN, "x", "開きました"), Observation(SHOT, None, "RuntimeError: x", error=True)]
    restored = loop.history_from_state(loop.history_to_state(history))
    assert [(o.step, o.text, o.error) for o in restored] == [(OPEN, "開きました", False), (SHOT, "RuntimeError: x", True)]


def test_plan_json_keeps_loop_state():
    plan = Plan(steps=[MAIL], loop_state={"task": "t", "model": "m", "route": "loop:prefix", "history": []})
    assert plan_from_json(plan_to_json(plan)).loop_state == plan.loop_state
    assert plan_from_json(plan_to_json(Plan(steps=[OPEN]))).loop_state is None


# ── main.py ─────────────────────────────────────

LOOP_PLAN = Plan(steps=[], loop=True, task="メモを開いてからメールで知らせて", route="loop:prefix", model="qwen2.5:7b")


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(main, "jobs", JobQueue())
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main, "ALLOWED_TELEGRAM_USER_IDS", frozenset({USER}))
    monkeypatch.setattr(main.agent, "plan", lambda text: LOOP_PLAN)
    execute = MagicMock(side_effect=lambda step: f"{step.tool} ok")
    monkeypatch.setattr(main.tm, "execute", execute)
    execute_plan = MagicMock(side_effect=lambda plan: [(s, "送信しました") for s in plan.steps])
    monkeypatch.setattr(main.tm, "execute_plan", execute_plan)
    script = Script(Decision(step=OPEN), Decision(step=MAIL, message="送信しました"))
    monkeypatch.setattr(main.agent.planner, "decide_loop_step", lambda task, history, model: script(history))
    return SimpleNamespace(execute=execute, execute_plan=execute_plan, script=script)


def _update():
    message = SimpleNamespace(text="じっくり …", chat_id=USER, reply_text=AsyncMock(), reply_photo=AsyncMock())
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=USER))


def _texts(message):
    return [c.args[0] for c in message.reply_text.call_args_list]


def _approval_id(update):
    markup = update.message.reply_text.call_args_list[-1].kwargs["reply_markup"]
    return markup.inline_keyboard[0][0].callback_data.partition(":")[2]


def _press(action, approval_id):
    message = SimpleNamespace(chat_id=USER, reply_text=AsyncMock(), reply_photo=AsyncMock())
    query = SimpleNamespace(data=f"{action}:{approval_id}", message=message,
                            answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
    run_and_drain(main.on_approval_decision(
        SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=USER)), None))
    return message


def test_approval_resumes_loop_with_result(bot):
    update = _update()
    run_and_drain(main.receive(update, None))
    assert "続きを進めます" in "".join(_texts(update.message))

    bot.script.decisions.append(Decision(message="メモを開いてメールを送りました"))
    message = _press(main.APPROVE, _approval_id(update))

    bot.execute_plan.assert_called_once()
    assert bot.execute_plan.call_args.args[0].steps == [MAIL]
    # 続きの判断には、承認前の手と承認した手の結果が渡る
    last_history = bot.script.histories[-1]
    assert [o.step.tool for o in last_history] == ["open_app", "mail_send"]
    assert last_history[1].text == "送信しました"
    assert _texts(message)[-1] == "メモを開いてメールを送りました"
    # 再開時に開始の案内は出さない
    assert not any("1手ずつ結果を見ながら" in t for t in _texts(message))

    runs = main.store.recent_runs(5)
    assert [r["route"] for r in runs[:3]] == ["loop:prefix", "loop:approval", "loop:prefix"]
    assert runs[0]["status"] == "succeeded" and runs[0]["tools"] == []


def test_rejection_does_not_resume(bot):
    update = _update()
    run_and_drain(main.receive(update, None))
    calls = len(bot.script.histories)

    message = _press(main.REJECT, _approval_id(update))

    bot.execute_plan.assert_not_called()
    assert len(bot.script.histories) == calls
    assert "中止しました" in _texts(message)[-1]


def test_failed_approved_step_is_fed_back(bot):
    bot.execute_plan.side_effect = RuntimeError("送信できません")
    update = _update()
    run_and_drain(main.receive(update, None))

    bot.script.decisions.append(Decision(message="送信に失敗したため止めました"))
    message = _press(main.APPROVE, _approval_id(update))

    assert bot.script.histories[-1][-1].error
    assert "送信できません" in bot.script.histories[-1][-1].text
    texts = _texts(message)
    assert any(t.startswith("⚠️ 承認した操作でエラー") for t in texts)
    assert texts[-1] == "送信に失敗したため止めました"


def test_second_approval_inside_resumed_loop_is_asked_again(bot):
    update = _update()
    run_and_drain(main.receive(update, None))

    second_mail = Step(tool="mail_send", args={"to": "b@example.com", "subject": "s", "body": "b"})
    bot.script.decisions.append(Decision(step=second_mail))
    message = _press(main.APPROVE, _approval_id(update))

    assert bot.execute_plan.call_count == 1  # 2通目は勝手に送らない
    last = message.reply_text.call_args_list[-1]
    assert "この内容で実行しますか" in last.args[0] and last.kwargs.get("reply_markup") is not None
