"""実行ループ。1手実行して結果を見てから、次の1手か完了かをローカルLLMに決めさせる。

対象は難易度 hard の依頼と、先頭に「じっくり」を付けた依頼。それ以外は従来どおり1回計画して実行する。

止まる条件:
- LLMが完了と判断した
- 最大 MAX_STEPS 手、全体 TIME_LIMIT_SECONDS 秒
- 同じツールと引数が2回続いた、エラーが2回続いた
- /cancel（次の手の前に止まる）
- 承認が必要な操作が出た（ループを終え、その操作を通常の承認ボタンで確認する）
"""
import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from agent.models import Step

LOOP_PREFIX = "じっくり"
MAX_STEPS = 5
TIME_LIMIT_SECONDS = 300
MAX_OBSERVATION_CHARS = 500
MAX_CONSECUTIVE_ERRORS = 2

# 結果
DONE = "done"
NEEDS_APPROVAL = "needs_approval"
LIMIT = "limit"
REPEATED = "repeated"
ERRORS = "errors"
CANCELLED = "cancelled"
UNDECIDED = "undecided"


def strip_loop_prefix(text: str):
    """「じっくり」で始まる依頼なら、残りの依頼文を返す。そうでなければ None。"""

    stripped = text.strip()

    if not stripped.startswith(LOOP_PREFIX):
        return None

    rest = stripped[len(LOOP_PREFIX):].lstrip(" 　、,:：")
    return rest or None


@dataclass
class Decision:
    """LLMの判断。step があれば次の1手、なければ完了。"""
    step: Optional[Step] = None
    message: str = ""


@dataclass
class Observation:
    step: Step
    result: Any = None
    text: str = ""
    error: bool = False


@dataclass
class LoopResult:
    status: str
    message: str = ""
    history: list = field(default_factory=list)
    pending: Optional[Step] = None
    decide_seconds: float = 0.0

    @property
    def executed(self) -> list:
        """実行した手（承認待ちで止めた手は含まない）。"""
        return [o.step for o in self.history]


def observe(step: Step, result) -> str:
    """LLMへ返す結果の要約。画像などの中身は渡さない。"""

    if step.tool == "take_screenshot":
        return "スクリーンショットを撮り、利用者へ送りました（画像の内容は読めません）。"

    if result is None:
        return "完了しました（戻り値なし）。"

    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    return text[:MAX_OBSERVATION_CHARS]


def format_history(history) -> str:
    if not history:
        return "（まだ何も実行していません）"

    lines = []

    for index, item in enumerate(history, start=1):
        args = ", ".join(f"{k}={v}" for k, v in item.step.args.items())
        mark = "エラー" if item.error else "結果"
        lines.append(f"{index}. {item.step.tool}({args})\n   {mark}: {item.text}")

    return "\n".join(lines)


async def run_loop(
    decide: Callable,           # (history) -> Decision。同期関数（別スレッドで呼ぶ）
    execute: Callable,          # (step) -> 結果。同期関数（別スレッドで呼ぶ）
    requires_approval: Callable,  # (step) -> bool
    on_step: Callable,          # async (index, step, result, error) 実行した手の通知と結果の送信
    cancelled: Callable,        # () -> bool
    max_steps=MAX_STEPS,
    time_limit=TIME_LIMIT_SECONDS,
    clock=time.monotonic,
) -> LoopResult:

    started = clock()
    history = []
    decide_seconds = 0.0
    errors_in_row = 0

    def result(status, message="", pending=None):
        return LoopResult(status, message, history, pending, round(decide_seconds, 2))

    for index in range(1, max_steps + 1):
        if cancelled():
            return result(CANCELLED, "取り消しました。")

        if clock() - started > time_limit:
            return result(LIMIT, f"{time_limit // 60}分を過ぎたため止めました。")

        decide_started = clock()
        decision = await asyncio.to_thread(decide, history)
        decide_seconds += clock() - decide_started

        if decision is None:
            return result(UNDECIDED, "次の操作を決められなかったため止めました。")

        if decision.step is None:
            return result(DONE, decision.message or "完了しました。")

        step = decision.step

        if history and not history[-1].error and (step.tool, step.args) == (history[-1].step.tool, history[-1].step.args):
            return result(REPEATED, "同じ操作を繰り返そうとしたため止めました。")

        if requires_approval(step):
            return result(NEEDS_APPROVAL, decision.message, pending=step)

        if cancelled():
            return result(CANCELLED, "取り消しました。")

        try:
            value = await asyncio.to_thread(execute, step)
        except Exception as e:
            # エラーの内容はローカルLLMにだけ渡し、次の手で対処させる
            history.append(Observation(step, None, f"{type(e).__name__}: {str(e)[:200]}", error=True))
            errors_in_row += 1
            await on_step(index, step, None, True)

            if errors_in_row >= MAX_CONSECUTIVE_ERRORS:
                return result(ERRORS, f"{step.tool} でエラーが続いたため止めました。")
            continue

        errors_in_row = 0
        history.append(Observation(step, value, observe(step, value)))
        await on_step(index, step, value, False)

    return result(LIMIT, f"{max_steps}手で終わらなかったため止めました。")
