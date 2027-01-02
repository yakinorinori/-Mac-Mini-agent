"""朝のブリーフィングの追加項目と、日次・週次の振り返り。

ブリーフィング（/brief の毎朝の通知と「今日の予定を教えて」）に添えるもの:
- 天気（/weather 地名 で設定した地点。Open-Meteo）
- 未読メールの要約（/mailbrief on の時だけ。当日のみ。差出人と件名をローカルLLMで要約）
- その日が期限のタスク、期限切れのタスク

振り返り:
- 毎晩21:00「今日の振り返り」: 完了したタスク、追加したタスク、明日の予定と期限のタスク
- 毎週日曜20:00「今週の振り返り」: 今週完了したタスク、残っているタスク、来週の予定と期限。
  期限切れのタスクは [来週の月曜に移す] ボタンで引き継げる
- 「今日の振り返り」「今週の振り返り」「今日の天気」「明日の天気」と送っても出す
"""
import asyncio
import re
from datetime import date, datetime, time, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant import llm, mail, weather
from assistant.dates import DIGITS, day_label, parse_due
from assistant.feature import DailyJob, Feature
from assistant.features import tasks as task_feature
from assistant.runtime import RT, helper_available, notify

_DAILY = re.compile(r"^(?:今日|本日)の振り返り(?:を?(?:して|見せて|教えて))?[。!！?？]*$")
_WEEKLY = re.compile(r"^今週の振り返り(?:を?(?:して|見せて|教えて))?[。!！?？]*$")
_WEATHER = re.compile(r"^(?P<when>今日|本日|明日|あした|明後日|あさって|\d{1,2}月\d{1,2}日)?の?天気(?:は|を?教えて)?[。!！?？]*$")


# ── 部品 ───────────────────────────────────

async def weather_text(day):
    raw = RT.db.get("weather_location")
    if not raw or day < RT.now().date() or day > RT.now().date() + timedelta(days=weather.MAX_FORECAST_DAYS - 1):
        return None
    name, lat, lon = raw.split("|")
    try:
        value = await asyncio.to_thread(weather.forecast, float(lat), float(lon), day)
    except weather.WeatherError as e:
        return f"🌤 天気: {e}"
    return weather.describe(name, value)


async def mail_text():
    if RT.db.get("mail_brief") != "on":
        return None
    try:
        total, messages = await asyncio.to_thread(mail.unread)
    except mail.MailError as e:
        return f"📬 {e}"
    return await asyncio.to_thread(mail.summarize, total, messages)


def tasks_text(day, today):
    tasks = RT.db.open_tasks()
    due_that_day = [t for t in tasks if t["due"] == day.isoformat()]
    overdue = [t for t in tasks if t["due"] and date.fromisoformat(t["due"]) < today] if day == today else []
    if not due_that_day and not overdue:
        return None
    lines = ["📝 タスク"]
    lines += [f"・{task_feature.format_task(t, today)}" for t in overdue + due_that_day]
    return "\n".join(lines)


async def events_between(start_day, days):
    if not helper_available():
        return None
    start = datetime.combine(start_day, time(0), tzinfo=RT.tz)
    try:
        return await asyncio.to_thread(RT.helper.events, start, start + timedelta(days=days))
    except Exception:
        return None


def _event_line(event):
    if event.get("all_day"):
        return f"・{event.get('title', '')}（終日）"
    start = datetime.fromisoformat(event["start"]).astimezone(RT.tz)
    return f"・{start.month}/{start.day} {start:%H:%M} {event.get('title', '')}"


# ── ブリーフィング ───────────────────────────

async def briefing(day):
    today = RT.now().date()
    parts = [await weather_text(day)]
    if day == today:
        parts.append(await mail_text())
    parts.append(tasks_text(day, today))
    text = "\n\n".join(p for p in parts if p)
    return text or None


# ── 振り返り ─────────────────────────────────

COMMENT_SETTING = "review_comment"
COMMENT_MAX = 80


def review_comment(period: str, done, overdue, added: int = 0, upcoming: int = 0):
    """振り返りの最後に添える一言（ローカルLLM）。使えない時や /reviewcomment off の時は None。"""

    if RT.db.get(COMMENT_SETTING, "on") == "off":
        return None
    facts = (
        f"期間: {period}\n完了したタスク（{len(done)}件）: " + ("、".join(t["title"] for t in done[:10]) or "なし")
        + f"\n期限切れの未完了: {len(overdue)}件\n追加したタスク: {added}件\nこの先の予定: {upcoming}件"
    )
    try:
        text = llm.ask_text(
            "あなたは個人の秘書です。次の振り返りを読んで、ねぎらいと次へのひとことを日本語1文（60文字以内）で書いてください。"
            "書かれていない事実は作らず、説教や箇条書きにしないでください。\n\n" + facts,
            temperature=0.5,
        )
    except llm.LLMError:
        return None
    line = next((row.strip(" 「」・-") for row in text.splitlines() if row.strip()), "")
    return f"💬 {line[:COMMENT_MAX]}" if line else None

def _day_bounds(day):
    start = datetime.combine(day, time(0), tzinfo=RT.tz).timestamp()
    return start, start + 86400


async def daily_review_text():
    now = RT.now()
    today = now.date()
    start, end = _day_bounds(today)
    done = RT.db.tasks_done_between(start, end)
    added = RT.db.tasks_created_between(start, end)
    tomorrow = today + timedelta(days=1)
    open_tasks = RT.db.open_tasks()
    due_tomorrow = [t for t in open_tasks if t["due"] == tomorrow.isoformat()]
    overdue = [t for t in open_tasks if t["due"] and date.fromisoformat(t["due"]) <= today]

    lines = [f"🌙 {day_label(today)}の振り返り"]
    lines.append(f"\n✅ 完了したタスク（{len(done)}件）")
    lines += [f"・{t['title']}" for t in done] or ["・なし"]
    if added:
        lines.append(f"\n➕ 今日追加したタスク: {len(added)}件")
    if overdue:
        lines.append(f"\n⚠️ 期限が今日まで・過ぎている未完了（{len(overdue)}件）")
        lines += [f"・{task_feature.format_task(t, today)}" for t in overdue]

    lines.append(f"\n📅 明日（{day_label(tomorrow)}）")
    events = await events_between(tomorrow, 1)
    if events is not None:
        lines += [_event_line(e) for e in events] or ["・予定なし"]
    lines += [f"・期限: {t['title']}" for t in due_tomorrow]
    comment = await asyncio.to_thread(review_comment, "今日", done, overdue, len(added), len(events or []) + len(due_tomorrow))
    if comment:
        lines.append(f"\n{comment}")
    return "\n".join(lines), overdue


async def weekly_review_text():
    now = RT.now()
    today = now.date()
    monday = today - timedelta(days=today.weekday())
    start = datetime.combine(monday, time(0), tzinfo=RT.tz).timestamp()
    done = RT.db.tasks_done_between(start, start + 7 * 86400)
    open_tasks = RT.db.open_tasks()
    next_monday = monday + timedelta(days=7)
    next_sunday = next_monday + timedelta(days=6)
    overdue = [t for t in open_tasks if t["due"] and date.fromisoformat(t["due"]) <= today]
    next_week = [t for t in open_tasks if t["due"] and next_monday <= date.fromisoformat(t["due"]) <= next_sunday]
    no_due = [t for t in open_tasks if not t["due"]]

    lines = [f"🗓 今週（{day_label(monday)}〜）の振り返り"]
    lines.append(f"\n✅ 完了したタスク（{len(done)}件）")
    lines += [f"・{t['title']}" for t in done] or ["・なし"]
    lines.append(f"\n⏳ 未完了（{len(open_tasks)}件。うち期限切れ{len(overdue)}件、期限なし{len(no_due)}件）")
    lines += [f"・{task_feature.format_task(t, today)}" for t in overdue]

    lines.append(f"\n➡️ 来週（{day_label(next_monday)}〜）")
    events = await events_between(next_monday, 7)
    if events is not None:
        lines += [_event_line(e) for e in events] or ["・予定なし"]
    lines += [f"・期限: {task_feature.format_task(t, today)}" for t in next_week]
    if no_due:
        lines.append(f"\n💡 期限のないタスクが{len(no_due)}件あります。来週やるものには期限を付けましょう。")
    comment = await asyncio.to_thread(review_comment, "今週", done, overdue, 0, len(events or []) + len(next_week))
    if comment:
        lines.append(f"\n{comment}")
    return "\n".join(lines), overdue


def _carry_markup(overdue):
    if not overdue:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"➡️ 期限切れ{len(overdue)}件を来週の月曜に移す",
                                                       callback_data="as:briefing:postpone")]])


async def daily_review():
    text, overdue = await daily_review_text()
    await notify(text)


async def weekly_review():
    text, overdue = await weekly_review_text()
    await notify(text, reply_markup=_carry_markup(overdue))


# ── 会話とコマンド ─────────────────────────────

async def handle(message, text) -> bool:
    s = text.strip().translate(DIGITS)

    if _DAILY.match(s):
        review, _ = await daily_review_text()
        await message.reply_text(review)
        return True

    if _WEEKLY.match(s):
        review, overdue = await weekly_review_text()
        await message.reply_text(review, reply_markup=_carry_markup(overdue))
        return True

    match = _WEATHER.match(s)
    if match:
        if not RT.db.get("weather_location"):
            await message.reply_text("🌤 地点が未設定です。/weather 地名（例: /weather 世田谷区）で設定してください。")
            return True
        day = parse_due(match.group("when") or "今日", RT.now().date())[0] or RT.now().date()
        await message.reply_text(await weather_text(day) or "🌤 その日の天気は出せません（2週間先まで）。")
        return True

    return False


async def on_callback(query, payload):
    if payload != "postpone":
        return
    today = RT.now().date()
    next_monday = today - timedelta(days=today.weekday()) + timedelta(days=7)
    moved = 0
    for task in RT.db.open_tasks():
        if task["due"] and date.fromisoformat(task["due"]) <= today:
            RT.db.set_due(task["id"], next_monday)
            moved += 1
    await query.message.reply_text(f"➡️ {moved}件の期限を{day_label(next_monday)}にしました。")


async def cmd_weather(update, context):
    value = " ".join(context.args).strip() if context and context.args else ""
    if not value:
        raw = RT.db.get("weather_location")
        await update.message.reply_text(f"🌤 天気の地点: {raw.split('|')[0]}" if raw
                                        else "🌤 天気の地点は未設定です。/weather 地名 で設定してください。")
        return
    if value.lower() == "off":
        RT.db.delete("weather_location")
        await update.message.reply_text("🌤 ブリーフィングの天気をやめました。")
        return
    try:
        place = await asyncio.to_thread(weather.geocode, value[:50])
    except weather.WeatherError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    RT.db.set("weather_location", f"{place['name']}|{place['latitude']}|{place['longitude']}")
    await update.message.reply_text(f"🌤 天気の地点を「{place['name']}」にしました。")


async def cmd_reviewcomment(update, context):
    """/reviewcomment on|off。振り返りにローカルLLMの一言を添えるか。"""

    value = (context.args[0].lower() if context and context.args else "")
    if value in ("on", "off"):
        RT.db.set(COMMENT_SETTING, value)
    state = "オフ" if RT.db.get(COMMENT_SETTING, "on") == "off" else "オン"
    await update.message.reply_text(f"💬 振り返りの一言（Mac内のLLM）: {state}（/reviewcomment on|off）")


async def cmd_mailbrief(update, context):
    value = (context.args[0].lower() if context and context.args else "")
    if value in ("on", "off"):
        RT.db.set("mail_brief", value)
        await update.message.reply_text(
            "📬 朝のブリーフィングに未読メールの要約を入れます（差出人と件名だけをMac内で要約）。" if value == "on"
            else "📬 未読メールの要約をやめました。"
        )
        return
    state = "オン" if RT.db.get("mail_brief") == "on" else "オフ"
    await update.message.reply_text(f"📬 未読メールの要約: {state}（/mailbrief on または off）")


FEATURE = Feature(
    name="briefing",
    handle=handle,
    on_callback=on_callback,
    commands={"weather": cmd_weather, "mailbrief": cmd_mailbrief, "reviewcomment": cmd_reviewcomment},
    jobs=[
        DailyJob("daily_review", "daily_review_time", "21:00", daily_review),
        DailyJob("weekly_review", "weekly_review_time", "20:00", weekly_review, weekday=6),
    ],
    briefing=briefing,
    voice_actions=("postpone",),
    help="ブリーフィング: /brief の朝の通知に天気（/weather 地名）、未読メール（/mailbrief on）、タスクを追加。"
         "毎晩21時と日曜20時に振り返り",
)
