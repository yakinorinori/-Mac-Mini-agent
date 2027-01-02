import asyncio
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TimedOut
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from approvals import DEFAULT_TTL_SECONDS
from config import ALLOWED_TELEGRAM_USER_IDS, MODEL_ROUTER, TOKEN
from agent import loop as agent_loop
from agent.agent import Agent
from agent.models import Plan, Step
from datetime import datetime, time as clock_time, timedelta
from secretary import core as sec
from secretary import helper as sec_helper
from agent.learned_rules import MIN_SUCCESSES, WINDOW_DAYS, normalize_key
from agent.executor import ToolManager
from agent.schemas import plan_requires_approval
from context import Context
from heartbeat import INTERVAL_SECONDS, current_commit, state_dir, write_heartbeat
from jobs import JobQueue
from scheduler import Scheduler
from store import StoredApprovals, loggable_text, open_store
import assistant
import doctor
import speech
import voice
from tools.vscode.send_chat import open_dev_mode, type_into_vscode_chat, submit_vscode_chat

tm = ToolManager()
app_context = Context()
agent = Agent(app_context, registry=tm.registry, rule_lookup=lambda text: store.learned_level(text))
scheduler = Scheduler()
store = open_store(state_dir())
approvals = StoredApprovals(store)
jobs = JobQueue()
scheduled_timers = {}

# 既定の待ち時間では、画像の処理中に応答待ちが切れることがある
PHOTO_TIMEOUT_SECONDS = 60

# Telegramの1メッセージの上限(4096文字)より少し小さく区切る
MAX_MESSAGE_LENGTH = 4000

LABEL_LENGTH = 30

# 停止中にこれより長く実行時刻を過ぎた予約は、古すぎるので実行しない
LATE_LIMIT_SECONDS = 60 * 60

# 音声メモの上限。長い録音は文字起こしに時間がかかり、他の依頼を待たせるため
MAX_VOICE_SECONDS = 120

# 音声メモへの返答を読み上げるか(/voice で切り替え、再起動後も保つ)
VOICE_REPLY_SETTING = "voice_reply"

# 読み上げない返信(途中経過、文字起こしの表示、操作フロー、学習ルールの提案)
SILENT_PREFIXES = ("⏳", "📥", "🎙", "🔧", "🧠", "🔁")
APPROVAL_QUESTION = "この内容で実行しますか"
SPOKEN_APPROVAL = "実行してよいか、ボタンで確認してください。"

APPROVE = "approve"
REJECT = "reject"


def build_user_filter(allowed_user_ids):
    """許可ユーザーからの個人チャットの新規メッセージだけを受け付けるフィルタを作る。"""

    return (
        filters.UpdateType.MESSAGE
        & filters.ChatType.PRIVATE
        & filters.User(user_id=allowed_user_ids)
    )


def build_message_filter(allowed_user_ids):
    """コマンドを除くテキストを受け付けるフィルタを作る。"""

    return build_user_filter(allowed_user_ids) & filters.TEXT & ~filters.COMMAND


def build_photo_filter(allowed_user_ids):
    """写真（レシートなど）を受け付けるフィルタを作る。"""

    return build_user_filter(allowed_user_ids) & filters.PHOTO


def build_voice_filter(allowed_user_ids):
    """音声メモを受け付けるフィルタを作る。"""

    return build_user_filter(allowed_user_ids) & filters.VOICE


async def send_step_result(message, step, result) -> bool:
    """1手の結果のうち、ユーザーへ返すもの(検索結果、スクリーンショット)を送る。送信を確認できなければFalse。"""

    if step.tool == "google_search" and result:
        await message.reply_text(result)

    if step.tool == "take_screenshot" and result:
        with open(result, "rb") as photo:
            try:
                await message.reply_photo(
                    photo,
                    read_timeout=PHOTO_TIMEOUT_SECONDS,
                    write_timeout=PHOTO_TIMEOUT_SECONDS,
                )
            except TimedOut:
                # 届いている場合があるので、重複を避けて自動で再送しない
                await message.reply_text(
                    "⚠️ 画像の送信完了を確認できませんでした。届いていなければ、もう一度送ってください。"
                )
                return False

    return True


async def send_results(message, plan, results):
    """実行結果をユーザーへ返す。take_screenshotの結果(画像パス)は画像として送信する。"""

    for step, result in results:
        if not await send_step_result(message, step, result):
            return

    await message.reply_text(plan.message or "完了しました。")


# 実行中の実行ループ。/cancel で次の手の前に止めるため、利用者ごとに止める合図を持つ
active_loops: dict = {}

LOOP_STATUS = {
    agent_loop.DONE: "succeeded",
    agent_loop.CANCELLED: "rejected",
    agent_loop.NEEDS_APPROVAL: "handed_off",
}


async def run_agent_loop(update: Update, plan, text):
    """1手ずつ実行し、結果を見て次の手を決める。承認が必要な手はボタンでの確認へ回す。"""

    owner = update.effective_user.id
    message = update.message
    stop = threading.Event()
    active_loops[owner] = stop
    started = time.monotonic()

    await message.reply_text(
        f"🔁 1手ずつ結果を見ながら進めます（最大{agent_loop.MAX_STEPS}手）。/cancel で次の手の前に止まります。"
    )

    async def on_step(index, step, value, error):
        await message.reply_text(f"🔁 {index}/{agent_loop.MAX_STEPS} {step.tool}" + (" ⚠️ エラー" if error else ""))

        if not error:
            await send_step_result(message, step, value)

    try:
        outcome = await agent_loop.run_loop(
            decide=lambda history: agent.planner.decide_loop_step(plan.task, history, plan.model),
            execute=tm.execute,
            requires_approval=lambda step: plan_requires_approval(Plan(steps=[step]), tm.registry),
            on_step=on_step,
            cancelled=stop.is_set,
        )
    finally:
        active_loops.pop(owner, None)

    executed = Plan(
        steps=outcome.executed, message=outcome.message,
        route=plan.route, model=plan.model, plan_seconds=outcome.decide_seconds,
    )
    store.record_run(executed, LOOP_STATUS.get(outcome.status, "failed"), time.monotonic() - started, text)

    if executed.steps:
        app_context.add(text, executed)

    if outcome.status == agent_loop.NEEDS_APPROVAL:
        await message.reply_text(f"🔁 次の操作は確認が必要なため、ループを止めました（{len(executed.steps)}手実行済み）。")
        pending = Plan(
            steps=[outcome.pending], message=outcome.message or "実行しました。",
            route="loop:approval", model=plan.model,
        )
        await request_approval(update, pending, text)
        return

    if outcome.status == agent_loop.DONE:
        await message.reply_text(outcome.message)
    else:
        await message.reply_text(f"⚠️ {outcome.message}（{len(executed.steps)}手実行済み）")


class RecordingMessage:
    """返信をそのまま送りつつ、読み上げる文章を記録する。"""

    def __init__(self, message):
        self._message = message
        self.spoken = []

    def __getattr__(self, name):
        return getattr(self._message, name)

    async def reply_text(self, text, **kwargs):
        part = spoken_part(text, kwargs.get("reply_markup"))

        if part:
            self.spoken.append(part)

        return await self._message.reply_text(text, **kwargs)


def spoken_part(text, reply_markup=None):
    """返信のうち読み上げる部分を返す。読み上げないものは None。"""

    if reply_markup is not None:
        # 承認ボタンは操作内容が長いので、確認を促す一言だけにする
        return SPOKEN_APPROVAL if APPROVAL_QUESTION in text else None

    if text.startswith(SILENT_PREFIXES):
        return None

    return text


def voice_reply_enabled():
    return store.get_setting(VOICE_REPLY_SETTING, "on") == "on"


async def reply_with_speech(message, texts):
    """記録した返信を読み上げ、音声メッセージで送る。"""

    if not texts or not voice_reply_enabled():
        return

    text = speech.speakable("\n".join(texts))

    if not text:
        return

    problems = speech.setup_problems()

    if problems:
        await message.reply_text("🔇 読み上げが未導入です: " + "、".join(problems))
        return

    started = time.monotonic()

    try:
        with tempfile.TemporaryDirectory(prefix="agent-speech-") as directory:
            ogg = await asyncio.to_thread(speech.synthesize, text, Path(directory))

            with open(ogg, "rb") as audio:
                await message.reply_voice(
                    audio,
                    read_timeout=PHOTO_TIMEOUT_SECONDS,
                    write_timeout=PHOTO_TIMEOUT_SECONDS,
                )
    except Exception as e:
        print("読み上げエラー:", type(e).__name__)
        await message.reply_text(f"🔇 読み上げに失敗しました: {e}")
        return

    print(f"読み上げ: {len(text)}文字、{time.monotonic() - started:.1f}秒")


class ChatReplier:
    """再起動後に元のメッセージがなくても、同じチャットへ返信できるようにする。"""

    def __init__(self, bot, chat_id):
        self.bot = bot
        self.chat_id = chat_id

    async def reply_text(self, text, **kwargs):
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kwargs)

    async def reply_photo(self, photo, **kwargs):
        return await self.bot.send_photo(chat_id=self.chat_id, photo=photo, **kwargs)


def _rule_key(plan, text):
    return normalize_key(loggable_text(text, plan))


async def forget_learned_rule(plan, text, message):
    """学習ルールで振り分けた依頼が失敗や中止になったら、そのルールを外す。"""

    if not plan.route.startswith("learned:"):
        return

    key = _rule_key(plan, text)

    if key and store.remove_rule(key=key):
        await message.reply_text(f"🧠 学習ルール「{key}」を外しました。次からは通常の判定に戻します。")


async def maybe_propose_rule(plan, text, message):
    """LLMの判定で同じモデルが続けて成功した依頼を、ルールとして提案する。"""

    if not plan.route.startswith("classify:"):
        return

    key = _rule_key(plan, text)
    level = store.rule_candidate(key, time.time() - WINDOW_DAYS * 86400, MIN_SUCCESSES)

    if level is None:
        return

    rule_id = store.propose_rule(key, level)

    if rule_id is None:
        return

    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ 追加", callback_data=f"rule_yes:{rule_id}"),
        InlineKeyboardButton("🚫 追加しない", callback_data=f"rule_no:{rule_id}"),
    ]])
    await message.reply_text(
        f"🧠 「{key}」は直近{WINDOW_DAYS}日に {plan.model} で{MIN_SUCCESSES}回以上成功しました。\n"
        f"次から難易度の判定を省き、{plan.model} で計画しますか？（承認が必要な操作は今までどおり確認します）",
        reply_markup=buttons,
    )


async def execute_and_record(plan, text="", message=None):
    """ツールを別スレッドで実行し、経路と結果を記録する。"""

    started = time.monotonic()

    try:
        results = await asyncio.to_thread(tm.execute_plan, plan)
    except Exception:
        store.record_run(plan, "failed", time.monotonic() - started, text)
        if message is not None:
            await forget_learned_rule(plan, text, message)
        raise

    store.record_run(plan, "succeeded", time.monotonic() - started, text)
    return results


async def run_delayed(plan, message, text=""):
    """遅延実行の処理本体。時刻になるとキューから呼ばれる。"""

    try:
        results = await execute_and_record(plan, text, message)
        await send_results(message, plan, results)
    except Exception as e:
        print("エラー:", type(e).__name__)
        await message.reply_text(f"⚠️ 遅延実行でエラーが発生しました: {e}")


def schedule_stored(job_id, delay, plan, message, owner, loop, text=""):
    """時刻になったらキューへ入れるタイマーを登録する。実行中の処理と重ならないようにするため。"""

    holder = {}

    def fire():
        scheduled_timers.pop(holder.get("timer"), None)

        # /cancel 済みなら実行しない
        if not store.claim_scheduled(job_id):
            return

        async def enqueue():
            jobs.submit("遅延実行", lambda: run_delayed(plan, message, text), owner)

        try:
            asyncio.run_coroutine_threadsafe(enqueue(), loop).result(timeout=60)
        except Exception as e:
            print("遅延実行の登録エラー:", type(e).__name__)

    timer = scheduler.schedule(max(0, delay), fire)

    if timer is not None:
        holder["timer"] = timer
        scheduled_timers[timer] = owner


async def run_plan(message, plan, text, owner):
    """Planを実行、または遅延実行を予約する。"""

    if plan.delay:
        job_id = store.add_scheduled(owner, message.chat_id, time.time() + plan.delay, text, plan)
        schedule_stored(job_id, plan.delay, plan, message, owner, asyncio.get_running_loop(), text)
        # この時点では未実行なので、LLMが用意した完了文面は返さない
        await message.reply_text(
            f"⏰ {plan.delay}秒後に実行します。結果はあとで通知します。/cancel で取り消せます。"
        )
    else:
        results = await execute_and_record(plan, text, message)
        await send_results(message, plan, results)
        await maybe_propose_rule(plan, text, message)

    app_context.add(
        text,
        plan
    )


async def restore_scheduled(bot):
    """再起動前の予約を戻す。実行時刻を大きく過ぎたものは実行せずに知らせる。"""

    loop = asyncio.get_running_loop()
    now = time.time()
    restored = {}
    dropped = {}

    for row in store.list_scheduled():
        late = now - row["run_at"]

        if late > LATE_LIMIT_SECONDS:
            store.claim_scheduled(row["id"])
            dropped[row["chat_id"]] = dropped.get(row["chat_id"], 0) + 1
            continue

        replier = ChatReplier(bot, row["chat_id"])
        schedule_stored(row["id"], row["run_at"] - now, row["plan"], replier, row["user_id"], loop, row["text"])
        restored[row["chat_id"]] = restored.get(row["chat_id"], 0) + 1

    for chat_id in set(restored) | set(dropped):
        lines = []

        if restored.get(chat_id):
            lines.append(f"⏰ 再起動前の予約を{restored[chat_id]}件引き継ぎました。/cancel で取り消せます。")

        if dropped.get(chat_id):
            lines.append(f"⚠️ 停止中に実行時刻を1時間以上過ぎた予約を{dropped[chat_id]}件取り消しました。")

        try:
            await bot.send_message(chat_id=chat_id, text="\n".join(lines))
        except Exception as e:
            print("通知エラー:", type(e).__name__)


async def request_approval(update: Update, plan, text):
    """実行内容をすべて表示し、実行または中止のボタンを送る。"""

    approval_id = approvals.add(plan, text, update.effective_user.id)
    preview = (
        f"{plan.describe()}\n\n"
        f"この内容で実行しますか？({DEFAULT_TTL_SECONDS // 60}分で無効になります)"
    )
    chunks = [
        preview[start:start + MAX_MESSAGE_LENGTH]
        for start in range(0, len(preview), MAX_MESSAGE_LENGTH)
    ]
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ 実行", callback_data=f"{APPROVE}:{approval_id}"),
        InlineKeyboardButton("🚫 中止", callback_data=f"{REJECT}:{approval_id}"),
    ]])

    for chunk in chunks[:-1]:
        await update.message.reply_text(chunk)

    await update.message.reply_text(chunks[-1], reply_markup=buttons)


async def handle_text(update: Update, text: str, from_voice=False):

    # ── 開発モード ──────────────────────────────
    # 操作の語(開発モード、送信、終了)は入力した文字だけで受け付ける。聞き間違いで送信しないため
    if not from_voice and text.strip() == "開発モード":
        await asyncio.to_thread(open_dev_mode)
        app_context.dev_mode = True
        await update.message.reply_text(
            "🛠 開発モードを開始しました。送るトークがそのままVS Codeのチャットに入力されます。"
            "「送信」で送信、「終了」でモードを終了します。"
        )
        return

    if app_context.dev_mode:

        if from_voice:
            await asyncio.to_thread(type_into_vscode_chat, text)
            await update.message.reply_text(
                "VS Codeのチャット欄に入力しました。送信と終了は文字で送ってください。"
            )
            return

        if text.strip() == "終了":
            app_context.dev_mode = False
            await update.message.reply_text("開発モードを終了しました。")
            return

        if text.strip() == "送信":
            await asyncio.to_thread(submit_vscode_chat)
            await update.message.reply_text("VS Codeのチャットに送信しました。")
            return

        await asyncio.to_thread(type_into_vscode_chat, text)
        await update.message.reply_text("VS Codeのチャット欄に入力しました。")
        return

    if from_voice:
        # 音声メモとAlexaの言い回し（言いよどみ、漢数字、「〜してください」）を文字の依頼の形にそろえる
        text = assistant.normalize_spoken(text)

        # 「1つ目で」「取り消して」: 直前のアシスタントのボタンを音声で選ぶ（承認が必要な操作はボタンだけ）
        if await assistant.voice_choice(update.message, text):
            return

    # 新しい依頼なので、前の依頼のボタンは音声で選べないようにする
    assistant.forget_choices()

    await update.message.reply_text("⏳ 処理中です。")

    # ── アシスタント（タスク、情報収集など）。処理しなければ次へ ──
    if await assistant.handle(update.message, text):
        return

    # ── AI秘書（予定の登録、1日の予定）。agent-helper がなければ従来の処理へ ──
    if await handle_secretary(update, text):
        return

    # ── 音声で、ルールで読めなかった依頼はローカルLLMで言い換えてもう一度試す（アシスタントの話らしい時だけ） ──
    if from_voice and await assistant.understand(
        update.message, text,
        secretary=lambda message, rewritten: handle_secretary(SimpleNamespace(message=message), rewritten),
    ):
        return

    plan = await asyncio.to_thread(agent.plan, text)

    if plan is None:
        store.record_run(None, "not_understood", 0, text, route=getattr(agent.planner, "_route", "none"))
        await update.message.reply_text("分かりませんでした")
        return

    if plan.loop:
        await run_agent_loop(update, plan, text)
        return

    if not plan.steps:
        # 実行するものがない（対応不可やLLMの失敗）。返答だけ送る
        store.record_run(plan, "no_steps", 0, text)
        await update.message.reply_text(plan.message or "実行できる操作がありませんでした。")
        return

    if plan_requires_approval(plan, tm.registry):
        await request_approval(update, plan, text)
        return

    # LLMが選んだツールと操作フローをユーザーに提示する
    if plan.steps:
        await update.message.reply_text(plan.describe())

    await run_plan(update.message, plan, text, update.effective_user.id)


async def process_text(update: Update, text: str, from_voice=False):

    try:
        await handle_text(update, text, from_voice)
    except Exception as e:
        print("エラー:", type(e).__name__)
        await update.message.reply_text(f"⚠️ エラーが発生しました: {e}")


async def receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """処理をキューへ入れてすぐ戻る。実行中でも次のメッセージを受け付けるため。"""

    text = update.message.text

    print(f"受信: {len(text)}文字")

    ahead = jobs.submit(
        text[:LABEL_LENGTH],
        lambda: process_text(update, text),
        update.effective_user.id,
    )

    if ahead:
        await update.message.reply_text(
            f"📥 受け付けました（前に{ahead}件）。/cancel で未開始の処理を取り消せます。"
        )


async def transcribe_message(message):
    """音声メモを一時フォルダへ保存して文字起こしし、フォルダごと消す。"""

    with tempfile.TemporaryDirectory(prefix="agent-voice-") as directory:
        audio = Path(directory) / "voice.oga"
        file = await message.voice.get_file()
        await file.download_to_drive(audio)

        return await asyncio.to_thread(voice.transcribe, audio, Path(directory))


async def process_voice(update: Update):

    problems = voice.setup_problems()

    if problems:
        await update.message.reply_text(
            "🎙 音声認識が未導入です: " + "、".join(problems)
            + "\nMac miniで python -m voice --check を実行して確認してください。"
        )
        return

    started = time.monotonic()

    try:
        text = await transcribe_message(update.message)
    except Exception as e:
        print("文字起こしエラー:", type(e).__name__)
        await update.message.reply_text(f"⚠️ 文字起こしに失敗しました: {e}")
        return

    seconds = time.monotonic() - started
    print(f"文字起こし: {len(text)}文字、{seconds:.1f}秒")

    if not text:
        await update.message.reply_text(f"🎙 聞き取れませんでした（{seconds:.1f}秒）。")
        return

    await update.message.reply_text(f"🎙 「{text}」（文字起こし {seconds:.1f}秒）")

    # 返信を記録し、処理の後でまとめて読み上げる
    recorder = RecordingMessage(update.message)
    await process_text(
        SimpleNamespace(message=recorder, effective_user=update.effective_user), text, from_voice=True
    )
    await reply_with_speech(update.message, recorder.spoken)


async def process_photo(update: Update):
    """写真を一時フォルダに保存してアシスタントへ渡し、終わったら消す。"""

    with tempfile.TemporaryDirectory(prefix="agent-photo-") as directory:
        path = Path(directory) / "photo.jpg"
        file = await update.message.photo[-1].get_file()
        await file.download_to_drive(path)
        handled = await assistant.handle_photo(update.message, path)

    if not handled:
        await update.message.reply_text("📷 写真は、今のところレシートの読み取りだけに対応しています。")


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    print("受信: 写真")
    ahead = jobs.submit("写真", lambda: process_photo(update), update.effective_user.id)
    if ahead:
        await update.message.reply_text(f"📥 受け付けました（前に{ahead}件）。")


async def receive_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """音声メモをキューへ入れる。文字起こしもLLMと同じく1件ずつ実行する。"""

    duration = update.message.voice.duration or 0

    if duration > MAX_VOICE_SECONDS:
        await update.message.reply_text(
            f"🎙 音声は{MAX_VOICE_SECONDS}秒までです（{duration}秒）。短く分けて送ってください。"
        )
        return

    print(f"受信: 音声{duration}秒")

    ahead = jobs.submit(
        f"音声メモ（{duration}秒）",
        lambda: process_voice(update),
        update.effective_user.id,
    )

    if ahead:
        await update.message.reply_text(
            f"📥 受け付けました（前に{ahead}件）。/cancel で未開始の処理を取り消せます。"
        )


async def run_doctor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/doctor: 機能に必要なもの（agent-helper、カレンダーの許可、Ollama、音声、設定）がそろっているか確かめる。"""

    await update.message.reply_text("🩺 確認しています（カレンダーとOllamaに問い合わせるので少しかかります）。")
    report = await asyncio.to_thread(
        doctor.run, sec_helper, agent.planner, MODEL_ROUTER, voice, speech, store, assistant.RT.db, local_tz()
    )
    await update.message.reply_text(report)


async def toggle_voice_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/voice で切り替え、/voice on または /voice off で指定する。"""

    args = [arg.lower() for arg in (context.args or [])] if context else []

    if args and args[0] in ("on", "off"):
        enabled = args[0] == "on"
    else:
        enabled = not voice_reply_enabled()

    store.set_setting(VOICE_REPLY_SETTING, "on" if enabled else "off")

    if enabled:
        await update.message.reply_text("🔊 音声メモへの返答を読み上げます。/voice で切り替えられます。")
    else:
        await update.message.reply_text("🔇 読み上げをやめ、文字だけで返します。/voice で切り替えられます。")


# ── AI秘書 ──────────────────────────────────

SECRETARY_TTL_SECONDS = 30 * 60
SECRETARY_PREFIX = "secretary:"
BRIEF_POLL_SECONDS = 30
BRIEF_WINDOW_MINUTES = 30
SECRETARY_UNAVAILABLE = (
    "📋 AI秘書が未導入です。Mac miniで macos/agent_helper.swift をビルドしてください"
    "（swiftc -O macos/agent_helper.swift -o ~/agent/bin/agent-helper）。"
)


def setup_assistant():
    assistant.setup(state_dir(), planner=agent.planner, helper=sec_helper,
                    owner=lambda: primary_user(), allowed=ALLOWED_TELEGRAM_USER_IDS,
                    calendar=lambda: store.get_setting("secretary_calendar"))


def local_tz():
    return datetime.now().astimezone().tzinfo


def primary_user():
    """朝の通知の送り先。許可IDが1人ならその人、複数なら SECRETARY_TELEGRAM_USER_ID。"""

    configured = os.getenv("SECRETARY_TELEGRAM_USER_ID", "").strip()

    if configured:
        owner = int(configured) if configured.isdigit() else None
        return owner if owner in ALLOWED_TELEGRAM_USER_IDS else None

    return next(iter(ALLOWED_TELEGRAM_USER_IDS)) if len(ALLOWED_TELEGRAM_USER_IDS) == 1 else None


async def send_briefing(message, day):
    """その日の予定に、アシスタントの項目（天気、未読メール、タスクなど）を添えて送る。"""

    tz = local_tz()
    parts = []

    if sec_helper.available():
        start = datetime.combine(day, clock_time(0, 0), tzinfo=tz)
        try:
            events = await asyncio.to_thread(sec_helper.events, start, start + timedelta(days=1))
            parts.append(sec.briefing_text(day, events, tz))
        except sec_helper.HelperError as e:
            parts.append(f"⚠️ 予定を読めませんでした: {e}")
    else:
        parts.append(SECRETARY_UNAVAILABLE)

    parts += await assistant.briefing_sections(day)
    await message.reply_text("\n\n".join(parts))


async def handle_secretary(update, text) -> bool:
    """秘書の依頼なら処理して True。そうでなければ False（従来の処理へ）。"""

    now = datetime.now()
    day = sec.parse_briefing(text, now)

    if day is not None:
        await send_briefing(update.message, day)
        return True

    try:
        appointment = sec.parse_appointment(text, now)
    except ValueError:
        if not sec_helper.available():
            return False
        await update.message.reply_text("⚠️ 過去の日時のため、予定に入れられません。日付と時刻を確かめてください。")
        return True

    if appointment is None or not sec_helper.available():
        return False

    await propose_appointment(update.message, appointment)
    return True


async def propose_appointment(message, appointment):
    """用事の種類に応じて登録内容を提案し、ボタンで選んでもらう（ボタンが登録の承認になる）。"""

    tz = local_tz()
    home = store.get_setting("home_address")
    options, errors = [], {}

    if appointment.kind == sec.OUTING and home:
        await message.reply_text("⏳ 電車と車の経路を調べています。")
        options, errors = await asyncio.to_thread(sec.travel_options, appointment, home, sec_helper.route, tz)

    pending_id = secrets.token_hex(4)
    store.set_setting(SECRETARY_PREFIX + pending_id, json.dumps({
        "appointment": appointment.to_dict(),
        "options": [option.to_dict() for option in options],
        "created": time.time(),
    }, ensure_ascii=False))

    rows = [[InlineKeyboardButton(f"{sec.MODE_LABELS[o.mode]}で登録", callback_data=f"sec:{pending_id}:{o.mode}")]
            for o in options]
    label = "📅 移動なしで登録" if appointment.kind == sec.OUTING else "✅ 登録"
    rows.append([InlineKeyboardButton(label, callback_data=f"sec:{pending_id}:plain")])
    rows.append([InlineKeyboardButton("🚫 やめる", callback_data=f"sec:{pending_id}:no")])

    await message.reply_text(
        sec.proposal_text(appointment, options, errors, home_set=bool(home))
        + f"\n\n登録する内容を選んでください（{SECRETARY_TTL_SECONDS // 60}分で無効になります）。",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def on_secretary_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if update.effective_user.id not in ALLOWED_TELEGRAM_USER_IDS:
        await query.answer()
        return

    _, pending_id, choice = query.data.split(":")
    key = SECRETARY_PREFIX + pending_id
    raw = store.get_setting(key)
    store.delete_setting(key)
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)

    try:
        pending = json.loads(raw) if raw else None
    except ValueError:
        pending = None

    if not pending or time.time() - pending.get("created", 0) > SECRETARY_TTL_SECONDS:
        await query.message.reply_text("⌛ この提案は無効になりました。もう一度送ってください。")
        return

    appointment = sec.Appointment.from_dict(pending["appointment"])
    plan = Plan(steps=[Step(tool="secretary_add_event", args={"kind": appointment.kind})],
                route=f"secretary:{appointment.kind}")

    if choice == "no":
        store.record_run(plan, "rejected", 0, "")
        await query.message.reply_text("🚫 登録しませんでした。")
        return

    options = {o["mode"]: sec.TravelOption.from_dict(o) for o in pending.get("options", [])}
    option = options.get(choice)

    if choice not in ("plain",) and option is None:
        await query.message.reply_text("⚠️ 選んだ移動手段の提案が見つかりません。もう一度送ってください。")
        return

    tz = local_tz()
    arguments = sec.event_arguments(appointment, tz, option)
    started = time.monotonic()

    try:
        result = await asyncio.to_thread(
            sec_helper.add_event, calendar=store.get_setting("secretary_calendar"), **arguments
        )
    except sec_helper.HelperError as e:
        store.record_run(plan, "failed", time.monotonic() - started, "")
        await query.message.reply_text(f"⚠️ カレンダーに登録できませんでした: {e}")
        return

    store.record_run(plan, "succeeded", time.monotonic() - started, "")
    lines = [f"✅ カレンダー「{result.get('calendar', '')}」に登録しました。", sec.describe_appointment(appointment)]

    if option is not None:
        lines.append(f"{sec.MODE_LABELS[option.mode]}: {option.depart:%H:%M}に家を出る")
        lines.append(f"⏰ アラーム {option.alarm:%H:%M}（出発の{sec.ALARM_BEFORE_DEPARTURE}分前）")
        # iPhoneのアラームに気づかなかった時のために、Telegramでも知らせる（/depart で切り替え）
        if assistant.schedule_departure(appointment.title, arguments["start"], option.to_dict(), appointment.location):
            lines.append("🚶 出発の50分前と出発の時刻に、Telegramでも知らせます（/depart off で停止）。")
    elif appointment.kind == sec.TASK:
        lines.append(f"⏰ 当日{sec.TASK_ALARM_TIME:%H:%M}に通知します。")
    else:
        lines.append(f"⏰ 開始の{arguments['alarm_minutes']}分前に通知します。")

    await query.message.reply_text("\n".join(lines))


async def maybe_send_morning_briefing(bot, now=None):
    """設定した時刻（/brief）から30分以内に、その日の予定を1日1回送る。"""

    value = store.get_setting("brief_time")

    if not value:
        return

    now = now or datetime.now()
    hour, minute = (int(part) for part in value.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    if not target <= now < target + timedelta(minutes=BRIEF_WINDOW_MINUTES):
        return
    if store.get_setting("brief_last") == now.date().isoformat():
        return

    owner = primary_user()

    if owner is None:
        return

    store.set_setting("brief_last", now.date().isoformat())
    await send_briefing(ChatReplier(bot, owner), now.date())


async def morning_briefing_loop(bot):
    while True:
        try:
            await maybe_send_morning_briefing(bot)
        except Exception as e:
            print("[秘書] 朝の通知エラー:", type(e).__name__)

        await asyncio.sleep(BRIEF_POLL_SECONDS)


def _command_args(context):
    return " ".join(context.args).strip() if context and context.args else ""


async def set_home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/home 住所 で出発地を設定する。/home だけなら今の設定を表示する。"""

    value = _command_args(context)

    if not value:
        current = store.get_setting("home_address")
        await update.message.reply_text(
            f"🏠 出発地: {current}" if current else "🏠 出発地は未設定です。/home 住所 で設定してください（Mac内にだけ保存します）。"
        )
        return

    if len(value) > 200:
        await update.message.reply_text("⚠️ 住所は200文字までにしてください。")
        return

    store.set_setting("home_address", value)
    await update.message.reply_text(f"🏠 出発地を設定しました: {value}")


async def set_brief(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/brief 07:00 で毎朝その日の予定を送る。/brief off で止める。"""

    value = _command_args(context).replace("：", ":")

    if not value:
        current = store.get_setting("brief_time")
        await update.message.reply_text(
            f"⏰ 毎朝 {current} にその日の予定を送ります。/brief off で止めます。" if current
            else "⏰ 朝の予定の通知はオフです。/brief 07:00 のように設定してください。"
        )
        return

    if value.lower() == "off":
        store.delete_setting("brief_time")
        await update.message.reply_text("⏰ 朝の予定の通知を止めました。")
        return

    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value)

    if not match:
        await update.message.reply_text("使い方: /brief 07:00 または /brief off")
        return

    value = f"{int(match.group(1)):02d}:{match.group(2)}"
    store.set_setting("brief_time", value)
    await update.message.reply_text(f"⏰ 毎朝 {value} にその日の予定を送ります。")


async def set_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/calendar 名前 で登録先のカレンダーを決める。/calendar default で既定に戻す。"""

    value = _command_args(context)

    if not value:
        current = store.get_setting("secretary_calendar")
        await update.message.reply_text(f"📅 登録先: {current or '既定のカレンダー'}")
        return

    if value.lower() == "default":
        store.delete_setting("secretary_calendar")
        await update.message.reply_text("📅 登録先を既定のカレンダーに戻しました。")
        return

    store.set_setting("secretary_calendar", value[:100])
    await update.message.reply_text(f"📅 登録先を「{value[:100]}」にしました。")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """未開始の処理と予約中の遅延実行を取り消す。実行中の処理は止められない。"""

    owner = update.effective_user.id
    cancelled = jobs.cancel_pending(owner)
    timers = [timer for timer, timer_owner in scheduled_timers.items() if timer_owner == owner]

    for timer in timers:
        timer.cancel()
        scheduled_timers.pop(timer, None)

    removed = store.cancel_scheduled(owner)

    if removed:
        cancelled += [f"遅延実行 {removed}件"]

    loop_stop = active_loops.get(owner)

    if loop_stop is not None:
        loop_stop.set()

    lines = [f"🚫 取り消しました: {label}" for label in cancelled]

    if loop_stop is not None:
        lines.append("🔁 実行ループを次の手の前に止めます。")

    lines = lines or ["取り消せる処理はありません。"]
    running = jobs.running_label(owner)

    if running and loop_stop is None:
        lines.append(f"実行中の処理は止められません: {running}")

    await update.message.reply_text("\n".join(lines))


async def _acknowledge(query):
    """ボタンの読み込み表示を消してボタンを外す。失敗しても判断の処理は続ける。"""

    try:
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        print("承認ボタンの更新エラー:", e)


async def _run_approved(message, pending, owner):
    try:
        await run_plan(message, pending.plan, pending.text, owner)
    except Exception as e:
        print("エラー:", type(e).__name__)
        await message.reply_text(f"⚠️ エラーが発生しました: {e}")


async def on_approval_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query
    user_id = update.effective_user.id

    if user_id not in ALLOWED_TELEGRAM_USER_IDS:
        await query.answer()
        return

    action, _, approval_id = query.data.partition(":")
    pending = approvals.take(approval_id, user_id)

    await _acknowledge(query)

    message = query.message

    if pending is None:
        await message.reply_text("この確認はすでに処理済みか、期限切れです。実行していません。")
        return

    if action != APPROVE:
        store.record_run(pending.plan, "rejected", 0, pending.text)
        await message.reply_text("🚫 中止しました。実行していません。")
        await forget_learned_rule(pending.plan, pending.text, message)
        return

    ahead = jobs.submit(
        f"承認済み: {pending.text[:LABEL_LENGTH]}",
        lambda: _run_approved(message, pending, user_id),
        user_id,
    )

    if ahead:
        await message.reply_text(
            f"📥 承認しました（前に{ahead}件）。/cancel で開始前なら取り消せます。"
        )


async def heartbeat_loop(directory, name):
    commit = await asyncio.to_thread(current_commit)

    while True:
        try:
            write_heartbeat(directory, name, commit)
        except OSError as e:
            print("heartbeatエラー:", e.strerror)

        await asyncio.sleep(INTERVAL_SECONDS)


async def _on_start(app):
    directory = state_dir()

    if directory:
        name = os.getenv("AGENT_NAME", "prod")
        app.bot_data["heartbeat"] = asyncio.create_task(heartbeat_loop(directory, name))

        # 朝の予定の通知は本番だけ（stagingから重ねて送らない）
        if name == "prod":
            app.bot_data["briefing"] = asyncio.create_task(morning_briefing_loop(app.bot))
            app.bot_data["assistant"] = asyncio.create_task(assistant.scheduler_loop(app.bot))

    await restore_scheduled(app.bot)


async def _on_stop(app):
    for key in ("heartbeat", "briefing", "assistant"):
        task = app.bot_data.get(key)
        if task:
            task.cancel()

    jobs.close()

    for timer in list(scheduled_timers):
        timer.cancel()

    scheduled_timers.clear()


async def on_rule_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ルール提案と削除のボタンを処理する。"""

    query = update.callback_query

    if update.effective_user.id not in ALLOWED_TELEGRAM_USER_IDS:
        await query.answer()
        return

    await _acknowledge(query)
    action, _, raw_id = query.data.partition(":")
    rule_id = int(raw_id)

    if action == "rule_del":
        removed = store.remove_rule(rule_id=rule_id)
        await query.message.reply_text("🗑 ルールを削除しました。" if removed else "このルールはもうありません。")
        return

    decided = store.decide_rule(rule_id, accept=action == "rule_yes")

    if decided is None:
        await query.message.reply_text("この提案はすでに処理済みです。")
    elif action == "rule_yes":
        await query.message.reply_text(f"✅ 「{decided[0]}」のルールを追加しました。/rules で確認、削除できます。")
    else:
        await query.message.reply_text("🚫 追加しませんでした。この依頼は今後も提案しません。")


async def show_rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rules = store.active_rules()

    if not rules:
        await update.message.reply_text("学習ルールはありません。")
        return

    for rule in rules:
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("🗑 削除", callback_data=f"rule_del:{rule['id']}"),
        ]])
        await update.message.reply_text(f"「{rule['key']}」→ {rule['level']}", reply_markup=buttons)


def build_application():

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .post_init(_on_start)
        .post_shutdown(_on_stop)
        .build()
    )

    app.add_handler(
        MessageHandler(build_message_filter(ALLOWED_TELEGRAM_USER_IDS), receive)
    )
    app.add_handler(
        MessageHandler(build_voice_filter(ALLOWED_TELEGRAM_USER_IDS), receive_voice)
    )
    app.add_handler(
        MessageHandler(build_photo_filter(ALLOWED_TELEGRAM_USER_IDS), receive_photo)
    )
    app.add_handler(
        CommandHandler("cancel", cancel, filters=build_user_filter(ALLOWED_TELEGRAM_USER_IDS))
    )
    assistant.register_handlers(app, build_user_filter(ALLOWED_TELEGRAM_USER_IDS))
    for name, handler in (("home", set_home), ("brief", set_brief), ("calendar", set_calendar)):
        app.add_handler(CommandHandler(name, handler, filters=build_user_filter(ALLOWED_TELEGRAM_USER_IDS)))
    app.add_handler(
        CallbackQueryHandler(on_secretary_decision, pattern=r"^sec:[0-9a-f]{8}:(transit|automobile|plain|no)$")
    )
    app.add_handler(
        CommandHandler("voice", toggle_voice_reply, filters=build_user_filter(ALLOWED_TELEGRAM_USER_IDS))
    )
    app.add_handler(
        CommandHandler("doctor", run_doctor, filters=build_user_filter(ALLOWED_TELEGRAM_USER_IDS))
    )
    app.add_handler(
        CommandHandler("rules", show_rules, filters=build_user_filter(ALLOWED_TELEGRAM_USER_IDS))
    )
    app.add_handler(CallbackQueryHandler(on_rule_decision, pattern=r"^rule_(yes|no|del):[1-9][0-9]{0,9}$"))
    app.add_handler(
        CallbackQueryHandler(on_approval_decision, pattern=f"^({APPROVE}|{REJECT}):")
    )

    return app


setup_assistant()


def main():

    if not ALLOWED_TELEGRAM_USER_IDS:
        raise SystemExit(
            "ALLOWED_TELEGRAM_USER_IDS が未設定のため起動しません。"
            "操作を許可するTelegramユーザーIDを設定してください。"
        )

    app = build_application()

    print("Bot起動")

    app.run_polling()


if __name__ == "__main__":
    main()
