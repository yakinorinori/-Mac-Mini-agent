"""AIアシスタントの機能（タスク、ブリーフィング、情報収集など）。

main.py とのつなぎ目はこのファイルだけ:
- setup(): 起動時に1回（データベース、ローカルLLM、送信先）
- handle(message, text): 依頼文。処理したら True（main.py の通常の処理より先に試す）
- register_handlers(app, user_filter): コマンドとボタン
- scheduler_loop(bot): 定期実行（本番だけ）
- normalize_spoken(text): 音声メモとAlexaの依頼文の言い回しをそろえる
- understand(message, text): ルールで読めなかった音声の依頼を、ローカルLLMで言い換えてもう一度試す
- voice_choice(message, text): 音声でボタンを選ぶ（「1つ目で」「取り消して」）。forget_choices(): 新しい依頼の前に忘れる
- schedule_departure(...): AI秘書が移動つきの予定を登録した時、出発のお知らせを予約する
機能を足す時は assistant/features/ にファイルを作り、features/__init__.py の一覧に加える。
"""
import asyncio
import re
from datetime import timedelta
from pathlib import Path

from telegram.ext import CallbackQueryHandler, CommandHandler

from assistant import choices, interpret as understanding
from assistant.db import Database
from assistant.features import FEATURES
from assistant.runtime import RT
from assistant.spoken import normalize as normalize_spoken  # noqa: F401（main.py から使う）

POLL_SECONDS = 30
JOB_WINDOW_MINUTES = 30
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def setup(state_directory, planner=None, helper=None, owner=None, allowed=frozenset(), calendar=None):
    directory = Path(state_directory) if state_directory else Path.home() / "agent" / "state"
    RT.db = Database(directory / "assistant.db")
    RT.planner = planner
    RT.helper = helper
    RT.allowed = frozenset(allowed)
    if owner is not None:
        RT.owner = owner
    if calendar is not None:
        RT.calendar = calendar


class _Recorder:
    """返信にボタンがあれば覚える（音声で選べるように）。ほかはそのまま元のメッセージへ。"""

    def __init__(self, message):
        self._message = message

    def __getattr__(self, name):
        return getattr(self._message, name)

    async def reply_text(self, text, **kwargs):
        result = await self._message.reply_text(text, **kwargs)
        choices.remember(kwargs.get("reply_markup"))
        return result


async def handle(message, text) -> bool:
    message = _Recorder(message)
    for feature in FEATURES:
        if feature.handle is None:
            continue
        try:
            if await feature.handle(message, text):
                return True
        except Exception as e:
            print(f"[Assistant] {feature.name} エラー:", type(e).__name__)
            await message.reply_text(f"⚠️ {feature.name} の処理でエラーが発生しました: {type(e).__name__}")
            return True
    return False


class _Interpreted:
    """最初の返信の前に一言（「🧠 〜と受け取りました」など）を付ける。音声なら一緒に読み上げる。"""

    def __init__(self, message, note):
        self._message = message
        self._note = note

    def __getattr__(self, name):
        return getattr(self._message, name)

    async def reply_text(self, text, **kwargs):
        if self._note:
            text, self._note = f"{self._note}\n{text}", None
        return await self._message.reply_text(text, **kwargs)


async def understand(message, text, secretary=None) -> bool:
    """ルールで読めなかった依頼を、ローカルLLMで決まった言い方にしてから各機能に渡す。処理したら True。

    secretary: 予定の依頼を読む処理（main.py のAI秘書）。async (message, text) -> bool。
    言い換えた文はアシスタントの機能とAI秘書の提案だけに渡す（登録はどちらもボタン。従来のLLMの計画には渡さない）。
    """

    if not understanding.enabled() or not understanding.worth_asking(text):
        return False

    rewritten = await asyncio.to_thread(understanding.rewrite, text)
    if not rewritten:
        return False

    print("[Assistant] 言い換えで処理を試します")
    interpreted = _Interpreted(message, f"🧠 「{rewritten}」と受け取りました。")
    if await handle(interpreted, rewritten):
        return True
    return bool(secretary and await secretary(interpreted, rewritten))


async def briefing_sections(day) -> list[str]:
    """各機能のブリーフィング用の文章を集める。失敗した機能は飛ばす。"""

    sections = []
    for feature in FEATURES:
        if feature.briefing is None:
            continue
        try:
            text = await feature.briefing(day)
        except Exception as e:
            print(f"[Assistant] {feature.name} ブリーフィングのエラー:", type(e).__name__)
            continue
        if text:
            sections.append(text)
    return sections


async def handle_photo(message, path) -> bool:
    """写真を処理できる機能に順に渡す。処理したら True。"""

    message = _Recorder(message)
    for feature in FEATURES:
        if feature.handle_photo is None:
            continue
        try:
            if await feature.handle_photo(message, path):
                return True
        except Exception as e:
            print(f"[Assistant] {feature.name} 写真のエラー:", type(e).__name__)
            await message.reply_text(f"⚠️ 写真の処理でエラーが発生しました: {type(e).__name__}")
            return True
    return False


# ── 定期実行 ────────────────────────────────

def all_jobs():
    return [job for feature in FEATURES for job in feature.jobs]


def job_time(job):
    value = RT.db.get(job.setting, job.default)
    return None if value in (None, "", "off") else value


async def run_due_jobs(now):
    """時刻を過ぎて30分以内の処理を、1日1回だけ動かす。"""

    today = now.date().isoformat()

    for job in all_jobs():
        value = job_time(job)
        if value is None or (job.weekday is not None and now.weekday() != job.weekday):
            continue
        hour, minute = (int(part) for part in value.split(":"))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if not target <= now < target + timedelta(minutes=JOB_WINDOW_MINUTES):
            continue
        if RT.db.get(f"job_last:{job.name}") == today:
            continue
        RT.db.set(f"job_last:{job.name}", today)
        try:
            await job.run()
        except Exception as e:
            print(f"[Assistant] 定期実行 {job.name} エラー:", type(e).__name__)


async def run_ticks(now):
    minute = now.strftime("%Y-%m-%dT%H:%M")
    if RT.db.get("tick_last") == minute:
        return
    RT.db.set("tick_last", minute)
    for feature in FEATURES:
        if feature.tick is None:
            continue
        try:
            await feature.tick(now)
        except Exception as e:
            print(f"[Assistant] {feature.name} tick エラー:", type(e).__name__)


async def scheduler_loop(bot):
    RT.bot = bot
    while True:
        try:
            now = RT.now()
            await run_due_jobs(now)
            await run_ticks(now)
        except Exception as e:
            print("[Assistant] 定期実行エラー:", type(e).__name__)
        await asyncio.sleep(POLL_SECONDS)


# ── コマンドとボタン ───────────────────────────

async def cmd_times(update, context):
    """/times で定期実行の一覧、/times 名前 HH:MM|off で変更。"""

    args = list(context.args or []) if context else []
    jobs = {job.name: job for job in all_jobs()}

    if len(args) == 2 and args[0] in jobs:
        job, value = jobs[args[0]], args[1].replace("：", ":")
        if value.lower() == "off":
            RT.db.set(job.setting, "off")
            await update.message.reply_text(f"⏰ {job.name} を止めました。")
            return
        match = _TIME.match(value)
        if not match:
            await update.message.reply_text("使い方: /times 名前 07:30 または /times 名前 off")
            return
        value = f"{int(match.group(1)):02d}:{match.group(2)}"
        RT.db.set(job.setting, value)
        await update.message.reply_text(f"⏰ {job.name} を {value} にしました。")
        return

    weekdays = "月火水木金土日"
    lines = ["⏰ 定期実行（/times 名前 07:30 で変更、/times 名前 off で停止）"]
    for job in jobs.values():
        when = job_time(job) or "オフ"
        day = f"毎週{weekdays[job.weekday]}曜 " if job.weekday is not None else "毎日 "
        lines.append(f"・{job.name}: {day}{when}" if when != "オフ" else f"・{job.name}: オフ")
    await update.message.reply_text("\n".join(lines))


async def cmd_understand(update, context):
    """/understand on|off。音声の依頼をローカルLLMで言い換えるか。"""

    value = (context.args[0].lower() if context and context.args else "")
    if value in ("on", "off"):
        RT.db.set(understanding.SETTING, value)
    state = "オン" if RT.db.get(understanding.SETTING, "on") != "off" else "オフ"
    await update.message.reply_text(
        f"🧠 読めなかった音声の依頼をローカルLLMで言い換える: {state}（/understand on|off で切り替え）"
    )


async def cmd_features(update, context):
    lines = ["🤖 アシスタントでできること"] + [f"・{f.help}" for f in FEATURES if f.help]
    lines.append("・/times 定期実行の時刻の確認と変更")
    lines.append("・/understand 読めなかった音声の依頼をローカルLLMで言い換える（オン/オフ）")
    await update.message.reply_text("\n".join(lines))


class _RecordingQuery:
    """ボタンの処理が出す新しいボタン（チェックリストの書き換えなど）も覚える。"""

    def __init__(self, query):
        self._query = query
        self.message = _Recorder(query.message)

    def __getattr__(self, name):
        return getattr(self._query, name)

    async def edit_message_text(self, text, **kwargs):
        result = await self._query.edit_message_text(text, **kwargs)
        choices.remember(kwargs.get("reply_markup"))
        return result


class _VoiceQuery:
    """音声で選んだ時のボタンの代わり。返事は新しいメッセージで送る（元のメッセージは書き換えられないため）。"""

    def __init__(self, data, message):
        self.data = data
        self.message = message

    async def answer(self, *args, **kwargs):
        return None

    async def edit_message_reply_markup(self, *args, **kwargs):
        return None

    async def edit_message_text(self, text, **kwargs):
        return await self.message.reply_text(text, **kwargs)


async def _dispatch(query, data):
    _, name, payload = data.split(":", 2)
    feature = next((f for f in FEATURES if f.name == name and f.on_callback), None)

    if feature is None:
        return

    if not feature.keep_markup:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

    try:
        await feature.on_callback(query, payload)
    except Exception as e:
        print(f"[Assistant] {name} ボタンのエラー:", type(e).__name__)
        await query.message.reply_text(f"⚠️ 処理でエラーが発生しました: {type(e).__name__}")


async def on_callback(update, context):
    query = update.callback_query

    if update.effective_user.id not in RT.allowed:
        await query.answer()
        return

    await query.answer()
    await _dispatch(_RecordingQuery(query), query.data)


NO_CHOICE = "🔘 音声で選べる候補がありません（10分たったか、別の依頼の後です）。ボタンで選んでください。"
LOCKED = "🔒 「{label}」はカレンダー登録など承認が必要な操作なので、ボタンで押してください。"


def schedule_departure(title, start, option: dict, location=None) -> bool:
    """出発の50分前と出発の時刻のお知らせを予約する。/depart off の時は予約せず False。"""

    from assistant.features import departure
    if not departure.enabled():
        return False
    departure.schedule(title, start, option, location)
    return True


def forget_choices():
    """新しい依頼を受けた時に呼ぶ。前の依頼のボタンを、音声で取り違えて押さないようにする。"""
    choices.forget()


async def voice_choice(message, text) -> bool:
    """音声でアシスタントのボタンを選ぶ。処理したら True（選べない理由を返した時も True）。"""

    options = choices.current()
    option = choices.pick(text, options)

    if option is None:
        if choices.is_choice_phrase(text):
            # 「はい」「1つ目で」なのに選べない。ほかの処理（LLMなど）へは回さない
            await message.reply_text(NO_CHOICE if not options else "🔘 どのボタンか分かりませんでした。「1つ目で」のように番号で言うか、ボタンで選んでください。")
            return True
        return False

    if not option["safe"]:
        await message.reply_text(LOCKED.format(label=choices._core(option["label"])))
        return True

    choices.forget()
    print("[Assistant] 音声でボタンを選びました")
    query = _VoiceQuery(option["data"], _Recorder(_Interpreted(message, f"🔘 「{choices._core(option['label'])}」を選びました。")))
    await _dispatch(query, option["data"])
    return True


def register_handlers(app, user_filter):
    commands = {"times": cmd_times, "features": cmd_features, "understand": cmd_understand}
    for feature in FEATURES:
        commands.update(feature.commands)
    for name, callback in commands.items():
        app.add_handler(CommandHandler(name, callback, filters=user_filter))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^as:[a-z_]+:.{1,50}$"))
