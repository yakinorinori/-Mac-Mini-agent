"""会議・予定の前の事前ブリーフ。開始の15分前（/prebrief で変更）に、関連する情報をまとめて送る。

- 予定の時刻、場所、移動のメモ（AI秘書が入れたもの）
- 件名の言葉を含む保存メモ（assistant/notes）
- 同じ件名の前回の予定（過去60日）
- 件名の言葉を含む未完了のタスク
終日の予定は対象外。同じ予定には1回だけ送る。カレンダー（agent-helper）がない時は動かない。
"""
import asyncio
import re
from datetime import datetime, timedelta

from assistant import notes
from assistant.dates import day_label
from assistant.feature import Feature
from assistant.runtime import RT, helper_available, notify

DEFAULT_LEAD_MINUTES = 15
HISTORY_DAYS = 60
CACHE_SECONDS = 10 * 60
_SPLIT = re.compile(r"[\s　・、,/／()（）「」【】\[\]\-:：]+|との|と|の|で|に|へ")
_cache = {"at": None, "events": []}


def keywords(title: str) -> list[str]:
    words = [w for w in _SPLIT.split(title) if len(w) >= 2]
    return list(dict.fromkeys([title.strip(), *words]))[:6]


def lead_minutes():
    value = RT.db.get("prebrief_minutes", str(DEFAULT_LEAD_MINUTES))
    return None if value == "off" else int(value)


async def _events(now):
    """今から数時間の予定（10分ごとに読み直す）。"""

    if _cache["at"] is None or (now - _cache["at"]).total_seconds() > CACHE_SECONDS:
        _cache["events"] = await asyncio.to_thread(RT.helper.events, now - timedelta(hours=1), now + timedelta(hours=6))
        _cache["at"] = now
    return _cache["events"]


async def build_brief(event, now) -> str:
    start = datetime.fromisoformat(event["start"]).astimezone(now.tzinfo)
    title = event.get("title") or "（無題）"
    minutes = max(0, int((start - now).total_seconds() // 60))
    lines = [f"🗂 まもなく（{minutes}分後）: {start:%H:%M} {title}"]
    if event.get("location"):
        lines.append(f"📍 {event['location']}")
    travel = next((row for row in (event.get("notes") or "").splitlines() if row.startswith("移動:")), None)
    if travel:
        lines.append(f"🚶 {travel.removeprefix('移動: ')}")

    words = keywords(title)

    found = {}
    for word in words:
        for hit in notes.search(word, limit=3):
            found.setdefault(hit["id"], hit)
    if found:
        lines.append("\n📌 関連するメモ")
        for hit in list(found.values())[:3]:
            first = hit["summary"].splitlines()[0] if hit["summary"] else ""
            lines.append(f"・{hit['title']}: {first}")

    try:
        past = await asyncio.to_thread(RT.helper.events, now - timedelta(days=HISTORY_DAYS), now - timedelta(hours=1))
    except Exception:
        past = []
    previous = [e for e in past if (e.get("title") or "").strip() == title.strip() and not e.get("all_day")]
    if previous:
        last = previous[-1]
        last_start = datetime.fromisoformat(last["start"]).astimezone(now.tzinfo)
        lines.append(f"\n🕘 前回: {day_label(last_start.date())} {last_start:%H:%M}")
        if last.get("notes") and not last["notes"].startswith("移動:"):
            lines.append(f"　メモ: {last['notes'].splitlines()[0][:100]}")

    related = [t for t in RT.db.open_tasks() if any(w in t["title"] for w in words[1:] or words)]
    if related:
        lines.append("\n📝 関連するタスク")
        lines += [f"・{t['title']}" for t in related[:3]]

    if len(lines) <= 3:
        lines.append("\n（関連するメモやタスクは見つかりませんでした）")
    return "\n".join(lines)


async def tick(now):
    lead = lead_minutes()
    if lead is None or not helper_available():
        return

    try:
        events = await _events(now)
    except Exception:
        return

    for event in events:
        if event.get("all_day"):
            continue
        start = datetime.fromisoformat(event["start"]).astimezone(now.tzinfo)
        if not now < start <= now + timedelta(minutes=lead):
            continue
        key = f"prebrief:{event.get('title', '')}:{event['start']}"
        if RT.db.get(key):
            continue
        RT.db.set(key, "1")
        await notify(await build_brief(event, now))


async def cmd_prebrief(update, context):
    value = (context.args[0] if context and context.args else "").strip()
    if value == "off":
        RT.db.set("prebrief_minutes", "off")
        await update.message.reply_text("🗂 事前ブリーフを止めました。")
    elif value.isdigit() and 5 <= int(value) <= 120:
        RT.db.set("prebrief_minutes", value)
        await update.message.reply_text(f"🗂 予定の{value}分前に事前ブリーフを送ります。")
    else:
        current = lead_minutes()
        state = f"予定の{current}分前" if current else "オフ"
        await update.message.reply_text(f"🗂 事前ブリーフ: {state}（/prebrief 15 または off。5〜120分）")


FEATURE = Feature(
    name="prebrief",
    tick=tick,
    commands={"prebrief": cmd_prebrief},
    help="事前ブリーフ: 予定の15分前に、関連メモ・前回の予定・関連タスク・移動を送る（/prebrief で変更）",
)
