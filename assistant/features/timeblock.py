"""タスクの時間をカレンダーの空き時間に確保する（タイムブロック）。

- 「3番を予定に入れて」「資料確認の時間を取って」→ 期限までの空き時間から候補を3つ。押した候補をカレンダーに登録
- 「今週のタスクを空き時間に入れて」→ 期限のあるタスクを、期限の近い順に重ならないよう割り当て、まとめて登録
- タスクを追加した時の [📅 時間を確保] ボタンからも使える
空き時間は平日の9〜18時（/focus で変更）。候補がなければ土日も探す。
カレンダーへの登録は、内容を表示したボタンを押した時だけ行う（ボタンが承認）。押した時にもう一度空きを確かめる。
"""
import asyncio
import json
import re
import secrets
import time
from datetime import datetime, time as clock, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant.dates import DIGITS, day_label
from assistant.feature import Feature
from assistant.runtime import RT, helper_available

DEFAULT_MINUTES = 30
DEFAULT_HOURS = "09:00-18:00"
HORIZON_DAYS = 7          # 期限のないタスク、まとめて入れる時に見る日数
CANDIDATES = 3
BATCH_LIMIT = 5
STEP_MINUTES = 30
LEAD_MINUTES = 15         # 今から少し先の枠にする（準備の時間）
ALARM_MINUTES = 10
PENDING_SECONDS = 30 * 60
EVENT_PREFIX = "📝 "

_VERB = r"(?:予定に入れて|カレンダーに入れて|スケジュールに入れて|時間を(?:取って|確保して|ブロックして|作って)|予定化して)"
_ONE = re.compile(rf"^(?P<num>\d{{1,5}})\s*番(?:の?タスク)?(?:を|の|は)?\s*(?:の?時間を?)?\s*{_VERB}[?？。!！]*$")
_TITLE = re.compile(rf"^(?P<title>[^\d\s].{{0,39}}?)(?:の時間)?\s*(?:を|は)?\s*{_VERB}[?？。!！]*$")
_ALL = re.compile(
    r"^(?:今週の|期限のある|残りの|未完了の)?(?:タスク|やること)(?:を|は)?\s*(?:全部|まとめて)?\s*"
    r"(?:空き時間|カレンダー|予定)に(?:入れて|割り当てて|組み込んで|並べて|配置して)[?？。!！]*$"
    r"|^タスクの時間を(?:取って|確保して|まとめて取って)[?？。!！]*$"
)
_HOURS = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)-([01]?\d|2[0-3]):([0-5]\d)$")


# ── 空き時間 ─────────────────────────────────

def work_hours():
    match = _HOURS.match(RT.db.get("focus_hours", DEFAULT_HOURS))
    if not match:
        match = _HOURS.match(DEFAULT_HOURS)
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    return clock(h1, m1), clock(h2, m2)


def busy_ranges(events, tz):
    ranges = []
    for event in events:
        if event.get("all_day"):
            continue
        try:
            ranges.append((datetime.fromisoformat(event["start"]).astimezone(tz),
                           datetime.fromisoformat(event["end"]).astimezone(tz)))
        except (KeyError, ValueError, TypeError):
            continue
    return ranges


def _first_start(now):
    """今から少し先の、30分区切りの時刻。"""
    start = now + timedelta(minutes=LEAD_MINUTES)
    extra = (-start.minute) % STEP_MINUTES
    return (start + timedelta(minutes=extra)).replace(second=0, microsecond=0)


def deadline_of(task, now):
    """この時刻までに終える。期限の日の業務終わり、期限がなければ1週間先。"""
    _, end = work_hours()
    if task.get("due"):
        due = datetime.fromisoformat(task["due"]).date()
        return datetime.combine(due, end, tzinfo=now.tzinfo)
    return datetime.combine(now.date() + timedelta(days=HORIZON_DAYS), end, tzinfo=now.tzinfo)


def open_slots(busy, now, deadline, minutes, weekends=False):
    """空いている枠を早い順に返す（業務時間内、予定と重ならない、期限までに終わる）。"""

    begin, end = work_hours()
    length = timedelta(minutes=minutes)
    first = _first_start(now)
    day = first.date()

    while day <= deadline.date():
        if weekends or day.weekday() < 5:
            cursor = max(first, datetime.combine(day, begin, tzinfo=now.tzinfo))
            day_end = min(datetime.combine(day, end, tzinfo=now.tzinfo), deadline)
            while cursor + length <= day_end:
                slot_end = cursor + length
                clash = [e for s, e in busy if s < slot_end and cursor < e]
                if not clash:
                    yield cursor, slot_end
                    cursor = slot_end
                else:
                    # 重なった予定の終わりから、30分区切りで探し直す
                    after = max(clash)
                    extra = (-after.minute) % STEP_MINUTES
                    cursor = max(cursor + timedelta(minutes=STEP_MINUTES),
                                 (after + timedelta(minutes=extra)).replace(second=0, microsecond=0))
        day += timedelta(days=1)


def candidates(busy, now, task, count=CANDIDATES):
    """1つのタスクの候補。なるべく別の日から選び、平日で足りなければ土日も見る。"""

    minutes = task.get("minutes") or DEFAULT_MINUTES
    deadline = deadline_of(task, now)

    for weekends in (False, True):
        picked, days = [], set()
        for slot in open_slots(busy, now, deadline, minutes, weekends):
            if slot[0].date() in days:
                continue
            picked.append(slot)
            days.add(slot[0].date())
            if len(picked) >= count:
                break
        if picked:
            return picked
    return []


def plan_batch(busy, now, tasks):
    """期限の近い順に、重ならない最初の枠を割り当てる。(割り当て, 入らなかったタスク)"""

    taken = list(busy)
    plan, missed = [], []
    for task in tasks:
        minutes = task.get("minutes") or DEFAULT_MINUTES
        deadline = deadline_of(task, now)
        slot = next(open_slots(taken, now, deadline, minutes), None)
        if slot is None:
            slot = next(open_slots(taken, now, deadline, minutes, weekends=True), None)
        if slot is None:
            missed.append(task)
            continue
        taken.append(slot)
        plan.append({"task_id": task["id"], "title": task["title"],
                     "start": slot[0].isoformat(), "end": slot[1].isoformat()})
    return plan, missed


def slot_label(start, end):
    return f"{day_label(start.date())} {start:%H:%M}〜{end:%H:%M}"


# ── 保存した提案 ───────────────────────────────

def _save_pending(kind, items):
    token = secrets.token_hex(4)
    RT.db.set(f"timeblock:{token}", json.dumps({"created": time.time(), "kind": kind, "items": items}, ensure_ascii=False))
    return token


def _take_pending(token):
    """1回だけ使える。期限切れなら None。"""
    key = f"timeblock:{token}"
    raw = RT.db.get(key)
    RT.db.delete(key)
    try:
        pending = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not pending or time.time() - pending.get("created", 0) > PENDING_SECONDS:
        return None
    return pending


def scheduled_at(task_id):
    value = RT.db.get(f"task_event:{task_id}")
    return datetime.fromisoformat(value) if value else None


# ── 処理 ───────────────────────────────────

async def _busy(now, until):
    start = datetime.combine(now.date(), clock(0), tzinfo=now.tzinfo)
    events = await asyncio.to_thread(RT.helper.events, start, max(until, start) + timedelta(days=1))
    return busy_ranges(events, now.tzinfo)


async def propose_one(message, task):
    now = RT.now()

    if deadline_of(task, now) <= _first_start(now):
        await message.reply_text(f"⚠️ 「{task['title']}」は期限を過ぎているため、時間を取れません。期限を変えてから試してください。")
        return

    try:
        busy = await _busy(now, deadline_of(task, now))
    except Exception as e:
        await message.reply_text(f"⚠️ カレンダーを読めませんでした: {type(e).__name__}")
        return

    slots = candidates(busy, now, task)
    minutes = task.get("minutes") or DEFAULT_MINUTES

    if not slots:
        await message.reply_text(f"🗓 「{task['title']}」（約{minutes}分）を期限までに入れられる空き時間がありませんでした。")
        return

    items = [{"task_id": task["id"], "title": task["title"], "start": s.isoformat(), "end": e.isoformat()} for s, e in slots]
    token = _save_pending("one", items)
    rows = [[InlineKeyboardButton(f"📅 {slot_label(s, e)}", callback_data=f"as:timeblock:pick:{token}:{i}")]
            for i, (s, e) in enumerate(slots)]
    rows.append([InlineKeyboardButton("🚫 やめる", callback_data=f"as:timeblock:no:{token}")])

    lines = [f"🗓 「{task['title']}」（約{minutes}分）の時間を取ります。入れる枠を選んでください。"]
    if task.get("due"):
        lines.append(f"期限: {day_label(datetime.fromisoformat(task['due']).date())}")
    previous = scheduled_at(task["id"])
    if previous:
        lines.append(f"（{day_label(previous.date())} {previous:%H:%M} にも入れてあります）")
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


async def propose_batch(message):
    now = RT.now()
    horizon = now.date() + timedelta(days=HORIZON_DAYS)
    targets = [t for t in RT.db.open_tasks()
               if t["due"] and datetime.fromisoformat(t["due"]).date() <= horizon and not scheduled_at(t["id"])]

    if not targets:
        await message.reply_text("🗓 1週間以内に期限があり、まだ時間を取っていないタスクはありません。")
        return

    overdue = [t for t in targets if deadline_of(t, now) <= _first_start(now)]
    targets = [t for t in targets if t not in overdue][:BATCH_LIMIT]

    try:
        busy = await _busy(now, max((deadline_of(t, now) for t in targets), default=now))
    except Exception as e:
        await message.reply_text(f"⚠️ カレンダーを読めませんでした: {type(e).__name__}")
        return

    plan, missed = plan_batch(busy, now, targets)
    lines = []

    if plan:
        lines.append("🗓 空き時間にこう入れます:")
        for item in plan:
            lines.append(f"・{slot_label(datetime.fromisoformat(item['start']), datetime.fromisoformat(item['end']))} {item['title']}")
    for task in missed:
        lines.append(f"⚠️ 期限までに空きなし: {task['title']}")
    for task in overdue:
        lines.append(f"⚠️ 期限切れ: {task['title']}（期限を変えてください）")

    if not plan:
        await message.reply_text("\n".join(lines) or "🗓 入れられるタスクはありませんでした。")
        return

    token = _save_pending("batch", plan)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ {len(plan)}件を登録", callback_data=f"as:timeblock:all:{token}"),
                                    InlineKeyboardButton("🚫 やめる", callback_data=f"as:timeblock:no:{token}")]])
    await message.reply_text("\n".join(lines), reply_markup=markup)


async def register(message, items):
    """カレンダーに登録する。押した時点の予定ともう一度照らし合わせ、重なる枠は入れない。"""

    now = RT.now()
    slots = [(datetime.fromisoformat(i["start"]), datetime.fromisoformat(i["end"])) for i in items]

    try:
        busy = await _busy(now, max(e for _, e in slots))
    except Exception as e:
        await message.reply_text(f"⚠️ カレンダーを読めませんでした: {type(e).__name__}")
        return

    done, skipped = [], []
    for item, (start, end) in zip(items, slots):
        task = RT.db.task(item["task_id"])
        if task is None or task["status"] != "open":
            skipped.append(f"{item['title']}（完了済み）")
            continue
        if start < now or any(s < end and start < e for s, e in busy):
            skipped.append(f"{item['title']}（{start:%H:%M}に別の予定が入りました）")
            continue
        try:
            await asyncio.to_thread(
                RT.helper.add_event, title=EVENT_PREFIX + task["title"], start=start, end=end,
                notes=f"アシスタントのタスク #{task['id']}", alarm_minutes=ALARM_MINUTES, calendar=RT.calendar(),
            )
        except Exception as e:
            skipped.append(f"{item['title']}（登録できませんでした: {type(e).__name__}）")
            continue
        RT.db.set(f"task_event:{task['id']}", start.isoformat())
        done.append(f"・{slot_label(start, end)} {task['title']}")

    lines = []
    if done:
        lines.append(f"✅ カレンダーに入れました（開始の{ALARM_MINUTES}分前に通知）:")
        lines += done
    if skipped:
        lines.append("入れなかったもの:")
        lines += [f"・{s}" for s in skipped]
    if skipped and not done:
        lines.append("もう一度「予定に入れて」と送ると、新しい候補を出します。")
    await message.reply_text("\n".join(lines))


def _find_by_title(name):
    hits = [t for t in RT.db.open_tasks() if name and (name in t["title"] or t["title"] in name)]
    return hits[0] if len(hits) == 1 else None


async def handle(message, text) -> bool:
    s = text.strip().translate(DIGITS)

    all_match = _ALL.match(s)
    one = _ONE.match(s)
    titled = None if one or all_match else _TITLE.match(s)
    task = None

    if titled:
        # 「歯医者をカレンダーに入れて」などタスクでないものは、AI秘書や従来の処理へ回す
        task = _find_by_title(titled.group("title").strip(" 、"))
        if task is None:
            return False

    if not (all_match or one or task):
        return False

    if not helper_available():
        await message.reply_text("📋 カレンダーを使うには agent-helper が必要です（Mac miniでビルドしてください）。")
        return True

    if all_match:
        await propose_batch(message)
        return True

    if one:
        task = RT.db.task(int(one.group("num")))
        if task is None or task["status"] != "open":
            await message.reply_text("その番号の未完了タスクはありません。「タスク」で一覧を確認できます。")
            return True

    await propose_one(message, task)
    return True


async def on_callback(query, payload):
    parts = payload.split(":")
    action = parts[0]

    if action == "task" and len(parts) == 2 and parts[1].isdigit():
        task = RT.db.task(int(parts[1]))
        if task is None or task["status"] != "open":
            await query.message.reply_text("このタスクは完了済みか、取り消されています。")
            return
        if not helper_available():
            await query.message.reply_text("📋 カレンダーを使うには agent-helper が必要です。")
            return
        await propose_one(query.message, task)
        return

    if len(parts) < 2:
        return
    pending = _take_pending(parts[1])

    if action == "no":
        await query.message.reply_text("🚫 カレンダーには入れませんでした。")
        return

    if pending is None:
        await query.message.reply_text("⌛ この提案は無効になりました。もう一度送ってください。")
        return

    if not helper_available():
        await query.message.reply_text("📋 カレンダーを使うには agent-helper が必要です。")
        return

    if action == "pick" and len(parts) == 3 and parts[2].isdigit() and int(parts[2]) < len(pending["items"]):
        await register(query.message, [pending["items"][int(parts[2])]])
    elif action == "all":
        await register(query.message, pending["items"])


async def cmd_focus(update, context):
    """/focus で作業に使う時間帯を表示、/focus 09:00-18:00 で変更。"""

    value = (context.args[0] if context and context.args else "").replace("：", ":").replace("〜", "-").replace("~", "-")
    if value:
        match = _HOURS.match(value)
        if not match or (int(match.group(1)), int(match.group(2))) >= (int(match.group(3)), int(match.group(4))):
            await update.message.reply_text("使い方: /focus 09:00-18:00")
            return
        h1, m1, h2, m2 = (int(g) for g in match.groups())
        RT.db.set("focus_hours", f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}")
    begin, end = work_hours()
    await update.message.reply_text(f"🗓 タスクの時間は平日の {begin:%H:%M}〜{end:%H:%M} から探します（/focus 09:00-18:00 で変更）。")


def time_button(task_id):
    """タスクを追加した時に付けるボタン。"""
    return InlineKeyboardButton("📅 時間を確保", callback_data=f"as:timeblock:task:{task_id}")


FEATURE = Feature(
    name="timeblock",
    handle=handle,
    on_callback=on_callback,
    commands={"focus": cmd_focus},
    voice_actions=("task",),
    help="タスクの時間確保: 「3番を予定に入れて」で空き時間の候補、「今週のタスクを空き時間に入れて」でまとめて登録（/focus で時間帯）",
)
