"""実行ループのテスト（Ollama、macOSの操作、Telegram通信はモックする）。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from agent import loop
from agent.loop import Decision, run_loop, strip_loop_prefix
from agent.models import Intent, Plan, Step
from agent.planner import Planner
from helpers import run_and_drain
from jobs import JobQueue

USER = 111


# ── 「じっくり」 ────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("じっくり 画面を見てSafariを閉じて", "画面を見てSafariを閉じて"),
    ("じっくり、メモを開いて", "メモを開いて"),
    ("じっくり", None),
    ("画面ちょうだい", None),
])
def test_strip_loop_prefix(text, expected):
    assert strip_loop_prefix(text) == expected


# ── run_loop ───────────────────────────────────

SHOT = Step(tool="take_screenshot", reason="見る")
OPEN = Step(tool="open_app", args={"name": "Notes"}, reason="開く")
MAIL = Step(tool="mail_send", args={"to": "a@example.com", "subject": "s", "body": "本文"})


class Script:
    """decide の偽物。順に判断を返し、受け取った履歴を記録する。"""

    def __init__(self, *decisions):
        self.decisions = list(decisions)
        self.histories = []

    def __call__(self, history):
        self.histories.append(list(history))
        return self.decisions.pop(0)


def _run(decide, execute=None, approval=lambda s: s.tool == "mail_send", cancelled=lambda: False, **kwargs):
    steps = []

    async def on_step(index, step, value, error):
        steps.append((index, step.tool, error))

    outcome = asyncio.run(run_loop(
        decide, execute or (lambda step: f"{step.tool} ok"), approval, on_step, cancelled, **kwargs
    ))
    return outcome, steps


def test_runs_steps_until_done_and_feeds_results_back():
    script = Script(Decision(step=SHOT), Decision(step=OPEN), Decision(message="メモを開きました"))

    outcome, steps = _run(script, execute=lambda step: "/tmp/shot.png" if step.tool == "take_screenshot" else "opened")

    assert outcome.status == loop.DONE
    assert outcome.message == "メモを開きました"
    assert outcome.executed == [SHOT, OPEN]
    assert steps == [(1, "take_screenshot", False), (2, "open_app", False)]
    # 2回目の判断には1手目の結果が渡る。画像のパスや中身は渡さない
    seen = script.histories[1][0]
    assert "スクリーンショット" in seen.text and "/tmp/shot.png" not in seen.text
    assert script.histories[2][1].text == "opened"


def test_stops_before_step_that_needs_approval():
    execute = MagicMock(return_value="ok")
    outcome, _ = _run(Script(Decision(step=SHOT), Decision(step=MAIL, message="送信します")), execute=execute)

    assert outcome.status == loop.NEEDS_APPROVAL
    assert outcome.pending == MAIL
    assert [c.args[0].tool for c in execute.call_args_list] == ["take_screenshot"]


def test_repeated_step_stops():
    outcome, _ = _run(Script(Decision(step=OPEN), Decision(step=OPEN)))
    assert outcome.status == loop.REPEATED
    assert len(outcome.executed) == 1


def test_error_is_observed_and_can_recover():
    calls = []

    def execute(step):
        calls.append(step.tool)
        if len(calls) == 1:
            raise RuntimeError("アプリが見つかりません")
        return "ok"

    script = Script(Decision(step=OPEN), Decision(step=SHOT), Decision(message="別の方法で完了"))
    outcome, steps = _run(script, execute=execute)

    assert outcome.status == loop.DONE
    assert script.histories[1][0].error
    assert "アプリが見つかりません" in script.histories[1][0].text
    assert steps[0] == (1, "open_app", True)


def test_two_errors_in_row_stop():
    def execute(step):
        raise RuntimeError("x")

    outcome, _ = _run(Script(Decision(step=OPEN), Decision(step=SHOT)), execute=execute)
    assert outcome.status == loop.ERRORS


def test_retrying_same_step_after_error_is_allowed():
    calls = []

    def execute(step):
        calls.append(step.tool)
        if len(calls) == 1:
            raise RuntimeError("一時的")
        return "ok"

    outcome, _ = _run(Script(Decision(step=OPEN), Decision(step=OPEN), Decision(message="完了")), execute=execute)
    assert outcome.status == loop.DONE


def test_max_steps():
    steps = [Decision(step=Step(tool="open_app", args={"name": f"App{i}"})) for i in range(10)]
    outcome, ran = _run(Script(*steps), max_steps=3)
    assert outcome.status == loop.LIMIT
    assert len(ran) == 3


def test_time_limit():
    now = [0.0]

    def decide(history):
        now[0] += 200
        return Decision(step=Step(tool="open_app", args={"name": f"A{len(history)}"}))

    outcome, ran = _run(decide, time_limit=300, clock=lambda: now[0])
    assert outcome.status == loop.LIMIT
    assert len(ran) == 2


def test_cancel_stops_before_next_step():
    flag = {"stop": False}

    def decide(history):
        if history:
            flag["stop"] = True
        return Decision(step=Step(tool="open_app", args={"name": f"A{len(history)}"}))

    outcome, ran = _run(decide, cancelled=lambda: flag["stop"])
    assert outcome.status == loop.CANCELLED
    assert len(ran) == 1


def test_undecided_stops():
    outcome, _ = _run(Script(None))
    assert outcome.status == loop.UNDECIDED


# ── Planner ────────────────────────────────────

def _planner(replies=()):
    planner = Planner(main.app_context, registry=main.tm.registry)
    create = MagicMock(side_effect=[
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=r))]) for r in replies
    ])
    planner._ollama_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    planner._classify = MagicMock(return_value="medium")
    return planner, create


def test_prefix_goes_to_loop_without_llm():
    planner, create = _planner()
    plan = planner.plan(Intent("じっくり 画面を見てから必要ならメモを開いて"))
    assert plan.loop and plan.task == "画面を見てから必要ならメモを開いて"
    assert plan.route == "loop:prefix"
    create.assert_not_called()
    planner._classify.assert_not_called()


def test_decision_step_is_validated():
    reply = json.dumps({"done": False, "step": {"tool": "open_app", "args": {"name": "Notes"}, "reason": "r"}})
    planner, _ = _planner([reply])
    decision = planner.decide_next("メモを開いて", [], "qwen2.5:7b")
    assert decision.step.tool == "open_app"


@pytest.mark.parametrize("reply", [
    json.dumps({"done": False, "step": {"tool": "rm_rf", "args": {}}}),
    json.dumps({"done": False, "step": {"tool": "open_app", "args": {"name": "Notes", "x": 1}}}),
    json.dumps({"done": False, "step": {"tool": "open_app", "args": {"app_name": "Notes"}}}),
    "JSONではない",
    "[1, 2]",
])
def test_invalid_decisions_are_rejected(reply):
    planner, _ = _planner([reply])
    assert planner.decide_next("依頼", [], "m") is None


def test_done_decision_and_think_block():
    reply = "<think>考え中</think>\n```json\n" + json.dumps({"done": True, "message": "終わりました"}) + "\n```"
    planner, _ = _planner([reply])
    decision = planner.decide_next("依頼", [], "deepseek-r1:7b")
    assert decision.step is None and decision.message == "終わりました"


def test_history_is_in_prompt():
    planner, create = _planner([json.dumps({"done": True, "message": "ok"})])
    history = [loop.Observation(OPEN, "x", "メモを開きました")]
    planner.decide_next("依頼", history, "m")
    prompt = create.call_args.kwargs["messages"][0]["content"]
    assert "open_app(name=Notes)" in prompt and "メモを開きました" in prompt


# ── main.py ────────────────────────────────────

LOOP_PLAN = Plan(steps=[], loop=True, task="画面を見てメモを開いて", route="loop:prefix", model="qwen2.5:7b")


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(main, "jobs", JobQueue())
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.agent, "plan", lambda text: LOOP_PLAN)
    execute = MagicMock(side_effect=lambda step: "opened")
    monkeypatch.setattr(main.tm, "execute", execute)
    return SimpleNamespace(execute=execute)


def _update(text="じっくり 画面を見てメモを開いて"):
    message = SimpleNamespace(text=text, chat_id=USER, reply_text=AsyncMock(), reply_photo=AsyncMock())
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=USER))


def _texts(update):
    return [c.args[0] for c in update.message.reply_text.call_args_list]


def _decisions(monkeypatch, *decisions):
    script = Script(*decisions)
    monkeypatch.setattr(main.agent.planner, "decide_loop_step", lambda task, history, model: script(history))
    return script


def test_loop_reports_progress_and_result(bot, monkeypatch):
    _decisions(monkeypatch, Decision(step=OPEN), Decision(message="メモを開きました"))
    update = _update()

    run_and_drain(main.receive(update, None))

    texts = _texts(update)
    assert any(t.startswith("🔁 1/") and "open_app" in t for t in texts)
    assert texts[-1] == "メモを開きました"
    run = main.store.recent_runs(1)[0]
    assert run["route"] == "loop:prefix" and run["status"] == "succeeded" and run["tools"] == ["open_app"]
    assert main.active_loops == {}


def test_loop_sends_screenshots(bot, monkeypatch, tmp_path):
    image = tmp_path / "shot.png"
    image.write_bytes(b"png")
    bot.execute.side_effect = lambda step: str(image)
    _decisions(monkeypatch, Decision(step=SHOT), Decision(message="撮りました"))
    update = _update()

    run_and_drain(main.receive(update, None))

    update.message.reply_photo.assert_awaited_once()


def test_step_needing_approval_shows_buttons_and_is_not_run(bot, monkeypatch):
    _decisions(monkeypatch, Decision(step=OPEN), Decision(step=MAIL, message="送信しました"))
    update = _update()

    run_and_drain(main.receive(update, None))

    assert [c.args[0].tool for c in bot.execute.call_args_list] == ["open_app"]
    last = update.message.reply_text.call_args_list[-1]
    assert "この内容で実行しますか" in last.args[0] and last.kwargs.get("reply_markup") is not None
    assert "mail_send" in last.args[0]
    assert main.store.recent_runs(1)[0]["status"] == "handed_off"


def test_cancel_stops_running_loop(bot, monkeypatch):
    def decide(task, history, model):
        if history:
            # 実行中に /cancel が届いた
            cancel_update = _update("/cancel")
            asyncio.run_coroutine_threadsafe(main.cancel(cancel_update, None), loop_ref["loop"]).result()
            loop_ref["reply"] = cancel_update.message.reply_text.call_args.args[0]
        return Decision(step=Step(tool="open_app", args={"name": f"A{len(history)}"}))

    loop_ref = {}
    monkeypatch.setattr(main.agent.planner, "decide_loop_step", decide)
    update = _update()

    async def scenario():
        loop_ref["loop"] = asyncio.get_running_loop()
        await main.receive(update, None)
        await main.jobs.join()

    asyncio.run(scenario())

    assert "実行ループを次の手の前に止めます" in loop_ref["reply"]
    assert bot.execute.call_count == 1
    assert _texts(update)[-1].startswith("⚠️ 取り消しました")
    assert main.store.recent_runs(1)[0]["status"] == "rejected"


def test_loop_routes_are_never_proposed_as_rules(bot, monkeypatch):
    for _ in range(4):
        _decisions(monkeypatch, Decision(step=OPEN), Decision(message="ok"))
        update = _update()
        run_and_drain(main.receive(update, None))
        assert not any("追加しますか" in t for t in _texts(update))


def test_progress_is_not_spoken():
    assert main.spoken_part("🔁 1/5 open_app") is None
