"""タスク管理。雑なメモからのタスク化、一覧、完了、期限の通知、空き時間に合うタスクの提案。

- 「来週の月曜までに〇〇の資料確認しなきゃ」→ 期限と優先度を読み取ってタスクにする（LLMなし）
- 「タスク」「やること」→ 一覧。「3番終わった」「資料確認 終わった」→ 完了
- 「今何やればいい？」「30分空いた」→ 空き時間（言われた時間か、次の予定まで）で終わるタスクを提案
- 毎朝（既定9:00、/taskdigest で変更）期限が今日・過ぎたタスクを知らせる
タスクはMac内のデータなので、登録はすぐ行い、取り消しボタンを付ける。
"""
import re
from datetime import datetime, time, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant import db as dbm
from assistant.dates import DIGITS, day_label, parse_due
from assistant.feature import DailyJob, Feature
from assistant.runtime import RT, helper_available, notify

HIGH, MEDIUM, LOW = 1, 2, 3
PRIORITY_LABEL = {HIGH: "高", MEDIUM: "中", LOW: "低"}
MAX_TITLE = 100
DEFAULT_MINUTES = 30
MAX_FREE_MINUTES = 240
SUGGEST_COUNT = 3

_CUES = re.compile(
    r"しなきゃ|しないと|やらなきゃ|やらないと|せねば|までに|忘れずに|タスク(?:追加|登録|に入れて|にして)"
    r"|todo|ToDo|TODO|リマインドして|やることに追加|[かさたなまらわがばぱ]なきゃ|なくちゃ"
)
# 「書かなきゃ」「確認しないと」→「書く」「確認する」（タイトルを読みやすくする）
_OBLIGATION = re.compile(r"(し|やら|[かさたなまらわがばぱ])(?:なきゃ|なくちゃ|ないと|ねば)")
_DICTIONARY = {"し": "する", "やら": "やる", "か": "く", "さ": "す", "た": "つ", "な": "ぬ", "ま": "む",
               "ら": "る", "わ": "う", "が": "ぐ", "ば": "ぶ", "ぱ": "ぷ"}
_SKIP = re.compile(r"メール|送信|@|＠|スクショ|スクリーンショット|検索|調べ|ググ|VS ?Code|開発モード")
_LIST = re.compile(
    r"^(?:今日の|今の|残りの|未完了の)?(?:タスク|やること|todo|ToDo|TODO)(?:の?一覧|リスト)?(?:は|を|って)?\s*"
    r"(?:見せて|教えて|確認(?:して)?|出して|読んで|何(?:が)?(?:ある|残って(?:る|いる))?|ある|残って(?:る|いる))?(?:かな|の|っけ)?[?？。!！]*$"
)
_DONE = re.compile(r"^(?:(?P<num>\d{1,5})\s*番?(?:の?タスク)?|(?P<title>.{1,60}?))\s*(?:を|は)?\s*(?:終わった|終わりました|おわった|完了|済んだ|済み|やった|done)[!！。]*$")
_NOW = re.compile(
    r"今(?:何|なに)(?:を|から)?(?:やる|する|すれば|やれば)|(?:何|なに)を?(?:すれば|やれば)(?:いい|良い)"
    r"|今やるべき|空き時間|(?P<amount>\d{1,3}(?:\.\d)?)\s*(?P<unit>分|時間)(?:くらい|ほど)?(?:ある|空いた|あいた|空き|暇)"
)
_HIGH = re.compile(r"至急|大至急|急ぎ|急いで|重要|大事|必ず|絶対|最優先")
_LOW = re.compile(r"いつか|暇な時|ひまな時|余裕があれば|そのうち|できれば")
_MINUTES = re.compile(r"[（(]?(?P<amount>\d{1,3}(?:\.\d)?)\s*(?P<unit>分|時間)(?:くらい|程度|ほど|で)?[）)]?")
_STRIP = re.compile(
    r"までに|まで|しなきゃ|しないと|やらなきゃ|やらないと|せねば|忘れずに|リマインドして|を?タスク(?:追加|登録|に入れて|にして)[:：]?"
    r"|を?やることに追加|todo[:：]?|ToDo[:：]?|TODO[:：]?|至急|大至急|急ぎで?|急いで|最優先で?|いつか|そのうち|できれば|余裕があれば|暇な時に?"
)

# 時間の目安（書かれていない時）。よくある言葉だけ
_ESTIMATES = [(re.compile(r"返信|確認|連絡|電話|予約|申し込"), 15), (re.compile(r"資料|作成|まとめ|書く|レビュー|準備"), 60)]


# ── 読み取り ─────────────────────────────────

def _minutes(match):
    amount = float(match.group("amount"))
    return int(amount * 60) if match.group("unit") == "時間" else int(amount)


def parse_task(text: str, today):
    """タスクとして読めたら dict（title, due, priority, minutes）を返す。"""

    s = text.strip().translate(DIGITS)

    if len(s) > 200 or "\n" in s or _SKIP.search(s) or not _CUES.search(s):
        return None

    due, span = parse_due(s, today)
    rest = s[:span[0]] + " " + s[span[1]:] if span else s

    minutes = None
    minutes_match = _MINUTES.search(rest)
    if minutes_match:
        minutes = _minutes(minutes_match)
        rest = rest[:minutes_match.start()] + " " + rest[minutes_match.end():]

    rest = _OBLIGATION.sub(lambda m: _DICTIONARY[m.group(1)], rest)
    title = _STRIP.sub(" ", rest)
    title = re.sub(r"\s+", " ", title).strip(" 、。!！?？")
    title = re.sub(r"(?<=[^\x00-\x7f])\s+(?=[^\x00-\x7f])", "", title)
    title = re.sub(r"^(?:の|に|は|を|、)+|(?:を|は|の)$", "", title).strip()

    if not title:
        return None

    priority = HIGH if _HIGH.search(s) else LOW if _LOW.search(s) else MEDIUM
    if priority == MEDIUM and due is not None and due <= today + timedelta(days=1):
        priority = HIGH

    if minutes is None:
        minutes = next((m for pattern, m in _ESTIMATES if pattern.search(title)), None)

    return {"title": title[:MAX_TITLE], "due": due, "priority": priority, "minutes": minutes}


# ── 表示 ───────────────────────────────────

def _due_text(task, today):
    if not task["due"]:
        return ""
    due = datetime.fromisoformat(task["due"]).date()
    mark = "⚠️ 期限切れ " if due < today else "🔥 今日まで " if due == today else ""
    return f"{mark}{day_label(due)}まで"


def format_task(task, today) -> str:
    parts = [f"{task['id']}. {task['title']}"]
    scheduled = RT.db.get(f"task_event:{task['id']}") if RT.db else None
    details = [d for d in (_due_text(task, today), f"優先度{PRIORITY_LABEL[task['priority']]}",
                           f"約{task['minutes']}分" if task["minutes"] else "",
                           f"📅{datetime.fromisoformat(scheduled):%m/%d %H:%M}" if scheduled else "") if d]
    return parts[0] + "（" + "、".join(details) + "）"


def list_text(tasks, today) -> str:
    if not tasks:
        return "📝 未完了のタスクはありません。"
    lines = [f"📝 未完了のタスク（{len(tasks)}件）"] + [format_task(t, today) for t in tasks]
    lines.append("\n終わったら「3番終わった」のように送ってください。")
    return "\n".join(lines)


def due_tasks(tasks, today):
    return [t for t in tasks if t["due"] and datetime.fromisoformat(t["due"]).date() <= today]


# ── 空き時間 ─────────────────────────────────

def pick_for(tasks, free_minutes, today):
    """空き時間で終わるタスクを、期限切れ→期限が近い→優先度の順に選ぶ。"""

    def key(task):
        due = datetime.fromisoformat(task["due"]).date() if task["due"] else None
        return (0 if due and due <= today else 1, due or datetime.max.date(), task["priority"], task["id"])

    fits = [t for t in tasks if (t["minutes"] or DEFAULT_MINUTES) <= free_minutes]
    return sorted(fits, key=key)[:SUGGEST_COUNT]


def free_until_next_event(now: datetime, events) -> int | None:
    """次の予定までの分（今日の予定から）。予定がなければ None。"""

    starts = []
    for event in events:
        if event.get("all_day"):
            continue
        start = datetime.fromisoformat(event["start"]).astimezone(now.tzinfo)
        end = datetime.fromisoformat(event["end"]).astimezone(now.tzinfo)
        if start <= now < end:
            return 0  # 予定の最中
        if start > now:
            starts.append(start)
    return int((min(starts) - now).total_seconds() // 60) if starts else None


# ── 処理 ───────────────────────────────────

def _added_markup(task_id, with_time=False):
    buttons = [InlineKeyboardButton("↩️ 取り消す", callback_data=f"as:tasks:undo:{task_id}")]
    if with_time:
        # 期限があり、カレンダーが使える時は、その場で時間を確保できるようにする
        buttons.append(InlineKeyboardButton("📅 時間を確保", callback_data=f"as:timeblock:task:{task_id}"))
    return InlineKeyboardMarkup([buttons])


async def _suggest(message, match, now):
    import asyncio

    today = now.date()
    tasks = RT.db.open_tasks()

    if match.group("amount"):
        free = _minutes(match)
        source = f"{free}分"
    elif helper_available():
        start = datetime.combine(today, time(0), tzinfo=now.tzinfo)
        try:
            events = await asyncio.to_thread(RT.helper.events, start, start + timedelta(days=1))
        except Exception:
            events = []
        until = free_until_next_event(now, events)
        if until == 0:
            await message.reply_text("🗓 今は予定の最中です。終わったら、また聞いてください。")
            return
        free = min(until, MAX_FREE_MINUTES) if until is not None else MAX_FREE_MINUTES
        source = f"次の予定まで{until}分" if until is not None else "今日はこのあと予定がありません"
    else:
        await message.reply_text("⏱ 空いている時間を教えてください（例: 30分ある）。")
        return

    picks = pick_for(tasks, free, today)

    if not picks:
        text = f"⏱ {source}。その時間で終わるタスクは見つかりませんでした。" + ("" if tasks else "（未完了のタスクはありません）")
        await message.reply_text(text)
        return

    lines = [f"⏱ {source}。この時間で片付けられそうなタスク:"]
    lines += [format_task(t, today) for t in picks]
    await message.reply_text("\n".join(lines))


async def handle(message, text) -> bool:
    now = RT.now()
    today = now.date()
    s = text.strip().translate(DIGITS)

    if _LIST.match(s):
        await message.reply_text(list_text(RT.db.open_tasks(), today))
        return True

    done = _DONE.match(s)
    if done:
        tasks = RT.db.open_tasks()
        if done.group("num"):
            target = next((t for t in tasks if t["id"] == int(done.group("num"))), None)
        else:
            name = done.group("title").strip(" 、")
            hits = [t for t in tasks if name and (name in t["title"] or t["title"] in name)]
            target = hits[0] if len(hits) == 1 else None
            if len(hits) > 1:
                await message.reply_text("どのタスクか分かりませんでした。番号で送ってください。\n" + list_text(hits, today))
                return True
            if not hits:
                return False  # タスクの話ではないかもしれないので、ほかの処理へ
        if target is None:
            await message.reply_text("その番号の未完了タスクはありません。「タスク」で一覧を確認できます。")
            return True
        RT.db.set_status(target["id"], dbm.DONE)
        left = len(tasks) - 1
        await message.reply_text(f"✅ 完了: {target['title']}（残り{left}件）")
        return True

    now_match = _NOW.search(s)
    if now_match:
        await _suggest(message, now_match, now)
        return True

    parsed = parse_task(s, today)
    if parsed:
        task_id = RT.db.add_task(parsed["title"], parsed["due"], parsed["priority"], parsed["minutes"])
        lines = [f"📝 タスクに追加しました: {parsed['title']}"]
        details = []
        if parsed["due"]:
            details.append(f"期限 {day_label(parsed['due'])}")
        details.append(f"優先度 {PRIORITY_LABEL[parsed['priority']]}")
        if parsed["minutes"]:
            details.append(f"目安 約{parsed['minutes']}分")
        lines.append("／".join(details))
        await message.reply_text("\n".join(lines), reply_markup=_added_markup(task_id, bool(parsed["due"]) and helper_available()))
        return True

    return False


async def on_callback(query, payload):
    action, _, value = payload.partition(":")

    if action == "undo" and value.isdigit():
        task = RT.db.task(int(value))
        if task and RT.db.set_status(task["id"], dbm.DELETED):
            await query.message.reply_text(f"↩️ 取り消しました: {task['title']}")
        else:
            await query.message.reply_text("取り消せませんでした（完了済みか、すでに取り消し済みです）。")


async def daily_digest():
    today = RT.now().date()
    due = due_tasks(RT.db.open_tasks(), today)
    if due:
        await notify("🔔 期限が今日まで・過ぎているタスク:\n" + "\n".join(format_task(t, today) for t in due))


async def cmd_tasks(update, context):
    await update.message.reply_text(list_text(RT.db.open_tasks(), RT.now().date()))


async def cmd_done(update, context):
    value = (context.args[0] if context and context.args else "").strip()
    if not value.isdigit():
        await update.message.reply_text("使い方: /done 番号（番号は「タスク」で確認）")
        return
    task = RT.db.task(int(value))
    if task and RT.db.set_status(task["id"], dbm.DONE):
        await update.message.reply_text(f"✅ 完了: {task['title']}")
    else:
        await update.message.reply_text("その番号の未完了タスクはありません。")


FEATURE = Feature(
    name="tasks",
    handle=handle,
    on_callback=on_callback,
    commands={"tasks": cmd_tasks, "done": cmd_done},
    jobs=[DailyJob("task_digest", "task_digest_time", "09:00", daily_digest)],
    voice_actions=("undo",),
    help="タスク: 「来週の月曜までに資料確認しなきゃ」で追加、「タスク」で一覧、「3番終わった」で完了、「30分空いた」で提案",
)
