"""返信の下書き。受け取ったメールやメッセージと指示から、ローカルLLMで返信案を作る。

- 「返信案 丁寧めに断る」の次の行以降に、受け取った文章を貼る
- 「返信案 日程候補を3つ出す」だけを先に送り、次のメッセージで文章を送ってもよい（10分以内）
- 指示に「日程」「候補」「空いて」があれば、カレンダーの空き時間（平日10〜18時、1時間）から候補を3つ入れる
- [🙇 もっと丁寧に] [✂️ 短く] [🔄 作り直す] で調整できる
返信を送ることはしない（文章を返すだけ）。受け取った文章はローカルLLMだけに渡す。
"""
import asyncio
import json
import re
import time
from datetime import datetime, time as clock, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant import llm
from assistant.dates import day_label
from assistant.feature import Feature
from assistant.runtime import RT, helper_available

PENDING_SECONDS = 10 * 60
MAX_BODY = 6000
_TRIGGER = re.compile(r"^(?:返信案|返信の下書き|返信を考えて|返事を考えて|返信文)[:：、\s]*(?P<instruction>[^\n]*)(?:\n(?P<body>.*))?$", re.DOTALL)
_SCHEDULE = re.compile(r"日程|候補|空いて|都合")
WORK_START, WORK_END = clock(10, 0), clock(18, 0)
SLOT_COUNT = 3

ADJUST = {
    "polite": "もっと丁寧で柔らかい言い回しにしてください。",
    "short": "要点だけにして、半分くらいの長さにしてください。",
    "retry": "別の言い回しで作り直してください。",
}


def free_slots(events, start_day, days=7, count=SLOT_COUNT, minutes=60, tz=None):
    """平日の10〜18時で、予定と重ならない枠を日付の早い順に選ぶ（1日1枠）。"""

    busy = []
    for e in events:
        if e.get("all_day"):
            continue
        busy.append((datetime.fromisoformat(e["start"]).astimezone(tz), datetime.fromisoformat(e["end"]).astimezone(tz)))

    slots = []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        cursor = datetime.combine(day, WORK_START, tzinfo=tz)
        end_of_day = datetime.combine(day, WORK_END, tzinfo=tz)
        while cursor + timedelta(minutes=minutes) <= end_of_day:
            candidate_end = cursor + timedelta(minutes=minutes)
            if not any(s < candidate_end and cursor < e for s, e in busy):
                slots.append((cursor, candidate_end))
                break
            cursor += timedelta(minutes=30)
        if len(slots) >= count:
            break
    return slots


def slot_text(slots):
    return "\n".join(f"・{day_label(s.date())} {s:%H:%M}〜{e:%H:%M}" for s, e in slots)


async def _slots():
    if not helper_available():
        return None
    now = RT.now()
    start_day = now.date() + timedelta(days=1)
    start = datetime.combine(start_day, clock(0), tzinfo=now.tzinfo)
    try:
        events = await asyncio.to_thread(RT.helper.events, start, start + timedelta(days=7))
    except Exception:
        return None
    return free_slots(events, start_day, tz=now.tzinfo)


def build_prompt(instruction, body, slots=None, adjustment=None, previous=None):
    parts = [
        "あなたは日本語のビジネス文書が得意な秘書です。次の受け取った文章への返信の下書きを書いてください。",
        f"指示: {instruction or '適切に返信する'}",
        "件名や署名は不要で、本文だけを書いてください。事実が分からない所は【】で空欄にしてください。",
    ]
    if slots:
        parts.append("日程の候補として、次の空き時間を使ってください:\n" + slot_text(slots))
    if previous and adjustment:
        parts.append(f"前回の下書き:\n{previous}\n\n調整: {adjustment}")
    parts.append(f"受け取った文章:\n{body[:MAX_BODY]}")
    return "\n\n".join(parts)


def _markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🙇 もっと丁寧に", callback_data="as:drafts:polite"),
        InlineKeyboardButton("✂️ 短く", callback_data="as:drafts:short"),
        InlineKeyboardButton("🔄 作り直す", callback_data="as:drafts:retry"),
    ]])


async def _draft(reply, instruction, body, adjustment=None, previous=None, slots=None):
    if slots is None and _SCHEDULE.search(instruction or ""):
        slots = await _slots()
    await reply("⏳ 返信案を作っています。", None)
    try:
        text = await asyncio.to_thread(llm.ask_text, build_prompt(instruction, body, slots, adjustment, previous))
    except llm.LLMError as e:
        await reply(f"⚠️ {e}", None)
        return
    RT.db.set("draft_last", json.dumps({"instruction": instruction, "body": body[:MAX_BODY], "draft": text,
                                        "slots": [[s.isoformat(), e.isoformat()] for s, e in slots or []]},
                                       ensure_ascii=False))
    note = "\n\n（空き時間から候補を入れています）" if slots else ""
    await reply(f"✉️ 返信案（コピーして使ってください）\n\n{text}{note}", _markup())


async def handle(message, text) -> bool:
    reply = lambda t, markup: message.reply_text(t, reply_markup=markup)
    pending = RT.db.get("draft_pending")

    if pending:
        RT.db.delete("draft_pending")
        data = json.loads(pending)
        if time.time() - data["at"] <= PENDING_SECONDS:
            await _draft(reply, data["instruction"], text)
            return True

    match = _TRIGGER.match(text.strip())
    if not match:
        return False

    instruction = match.group("instruction").strip()
    body = (match.group("body") or "").strip()

    if not body:
        RT.db.set("draft_pending", json.dumps({"instruction": instruction, "at": time.time()}, ensure_ascii=False))
        await message.reply_text("✉️ 返信したい文章（受け取ったメールやメッセージ）を、次のメッセージで送ってください。")
        return True

    await _draft(reply, instruction, body)
    return True


async def on_callback(query, payload):
    raw = RT.db.get("draft_last")
    if payload not in ADJUST or not raw:
        await query.message.reply_text("調整できる返信案がありません。")
        return
    data = json.loads(raw)
    slots = [(datetime.fromisoformat(s), datetime.fromisoformat(e)) for s, e in data.get("slots", [])]
    await _draft(lambda t, markup: query.message.reply_text(t, reply_markup=markup),
                 data["instruction"], data["body"], ADJUST[payload], data["draft"], slots)


FEATURE = Feature(
    name="drafts",
    handle=handle,
    on_callback=on_callback,
    voice_actions=("polite", "short", "retry"),
    help="返信案: 「返信案 丁寧めに断る」の下に受け取った文章を貼る。日程の依頼ならカレンダーの空きから候補を出す",
)
