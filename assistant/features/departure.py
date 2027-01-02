"""出発時刻のお知らせ。AI秘書で「電車で登録」「車で登録」した予定の、出発の50分前と出発の時刻にTelegramで知らせる。

- 50分前（カレンダーのアラームと同じ時刻）:「🚶 そろそろ準備を」と、出発時刻・手段・所要時間・経路
- 出発の時刻:「🚪 出発の時間です」
- iPhoneのアラームに気づかなかった時の保険。/depart off で止められる（カレンダーのアラームはそのまま）
- 送る前にカレンダーを読み、その予定が消されていたら送らない（カレンダーが読めない時は送る）
- [🔕 この予定は知らせない] で、その予定の残りのお知らせをやめる（音声でも選べる）
"""
import asyncio
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant.feature import Feature
from assistant.runtime import RT, helper_available, notify

SCHEMA = """
CREATE TABLE IF NOT EXISTS departures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    depart TEXT NOT NULL,
    prepare TEXT NOT NULL,
    mode TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    url TEXT,
    location TEXT,
    prepared INTEGER NOT NULL DEFAULT 0,
    departed INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0
);
"""
SETTING = "departure_notice"
WINDOW_MINUTES = 15     # 時刻を過ぎてもこの分までは送る（Botの再起動などで少し遅れた時）
MODE_NAME = {"transit": "🚃 電車", "automobile": "🚗 車"}


def ensure():
    RT.db.ensure(SCHEMA)


def enabled() -> bool:
    return RT.db.get(SETTING, "on") != "off"


def schedule(title, start: datetime, option: dict, location=None) -> int:
    """AI秘書が移動つきの予定を登録した時に呼ぶ。option は TravelOption.to_dict()。"""

    cleanup(RT.now())
    cursor = RT.db.execute(
        "INSERT INTO departures (title, start, depart, prepare, mode, minutes, url, location) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (title, start.isoformat(), option["depart"], option["alarm"], option["mode"], int(option["minutes"]),
         option.get("maps_url"), location),
    )
    return cursor.lastrowid


def _rows():
    ensure()
    return RT.db.rows("SELECT * FROM departures WHERE muted = 0 AND (prepared = 0 OR departed = 0) ORDER BY depart")


def _due(at: str, now: datetime) -> bool:
    moment = datetime.fromisoformat(at)
    return moment <= now < moment + timedelta(minutes=WINDOW_MINUTES)


async def _still_on_calendar(row) -> bool:
    """カレンダーにまだその予定があるか。読めない時は True（送る方に倒す）。"""

    if not helper_available():
        return True
    start = datetime.fromisoformat(row["start"])
    try:
        events = await asyncio.to_thread(RT.helper.events, start - timedelta(minutes=1), start + timedelta(minutes=1))
    except Exception:
        return True
    for event in events:
        try:
            same_start = abs((datetime.fromisoformat(event["start"]) - start).total_seconds()) < 60
        except (KeyError, ValueError, TypeError):
            continue
        if same_start and event.get("title") == row["title"]:
            return True
    return False


def _mute_markup(row_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔕 この予定は知らせない", callback_data=f"as:departure:mute:{row_id}")]])


def prepare_text(row) -> str:
    start, depart = datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["depart"])
    place = f"（{row['location']}）" if row["location"] else ""
    lines = [f"🚶 そろそろ準備を: {start:%H:%M} {row['title']}{place}",
             f"{depart:%H:%M} に家を出る（{MODE_NAME.get(row['mode'], row['mode'])} 約{row['minutes']}分）"]
    if row["url"]:
        lines.append(f"経路: {row['url']}")
    return "\n".join(lines)


def depart_text(row) -> str:
    start = datetime.fromisoformat(row["start"])
    return f"🚪 出発の時間です: {start:%H:%M} {row['title']}（{MODE_NAME.get(row['mode'], row['mode'])} 約{row['minutes']}分）"


async def tick(now):
    if not enabled():
        return
    for row in _rows():
        start = datetime.fromisoformat(row["start"])
        if now > start:
            # 始まった予定は、送っていないお知らせがあっても終える
            RT.db.execute("UPDATE departures SET prepared = 1, departed = 1 WHERE id = ?", (row["id"],))
            continue
        for column, at, text in (("prepared", row["prepare"], prepare_text), ("departed", row["depart"], depart_text)):
            if row[column] or not _due(at, now):
                continue
            RT.db.execute(f"UPDATE departures SET {column} = 1 WHERE id = ?", (row["id"],))
            if not await _still_on_calendar(row):
                RT.db.execute("UPDATE departures SET muted = 1 WHERE id = ?", (row["id"],))
                break
            await notify(text(row), reply_markup=_mute_markup(row["id"]) if column == "prepared" else None)


def cleanup(now):
    """始まって1日以上たった記録を消す。"""
    ensure()
    RT.db.execute("DELETE FROM departures WHERE start < ?", ((now - timedelta(days=1)).isoformat(),))


async def on_callback(query, payload):
    action, _, value = payload.partition(":")
    if action == "mute" and value.isdigit():
        ensure()
        RT.db.execute("UPDATE departures SET muted = 1 WHERE id = ?", (int(value),))
        await query.message.reply_text("🔕 この予定の出発のお知らせをやめました（カレンダーのアラームはそのままです）。")


async def cmd_depart(update, context):
    """/depart on|off。出発の50分前と出発の時刻に知らせるか。"""

    value = (context.args[0].lower() if context and context.args else "")
    if value in ("on", "off"):
        RT.db.set(SETTING, value)
    ensure()
    upcoming = RT.db.rows("SELECT * FROM departures WHERE muted = 0 AND departed = 0 AND start > ? ORDER BY depart LIMIT 5",
                          (RT.now().isoformat(),))
    lines = [f"🚶 出発のお知らせ: {'オン' if enabled() else 'オフ'}（/depart on|off）"]
    for row in upcoming:
        depart = datetime.fromisoformat(row["depart"])
        lines.append(f"・{depart:%m/%d %H:%M} 出発 {row['title']}")
    await update.message.reply_text("\n".join(lines))


FEATURE = Feature(
    name="departure",
    on_callback=on_callback,
    commands={"depart": cmd_depart},
    tick=tick,
    voice_actions=("mute",),
    help="出発のお知らせ: AI秘書で経路つきで登録した予定の、出発50分前と出発時刻にTelegramで知らせる（/depart）",
)
