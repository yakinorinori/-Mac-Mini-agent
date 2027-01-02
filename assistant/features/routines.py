"""定期リマインダーとチェックリスト。

定期リマインダー（決まった周期で知らせる）:
- 「毎週火曜の8時にゴミ出しをリマインド」「平日7時半に薬を飲むを通知して」「毎月25日に定期購入の確認を知らせて」
  周期: 毎日、平日、土日（週末）、毎週○曜、毎月N日、毎月末。時刻がなければ8:00
- /routine（一覧）、/routine del 番号。通知には [✅ やった] ボタン
- 名前が同じチェックリストがあれば、通知にそのリストを付ける（例: 「毎月1日に旅行の持ち物を通知」）

チェックリスト:
- 「チェックリスト 旅行の持ち物: 充電器、歯ブラシ、財布」で作る（同じ名前なら作り直し）
- 「旅行の持ち物リスト」「チェックリスト 旅行の持ち物」で表示。項目のボタンで ✅ を付け外し、[↺ リセット]
- /checklist（一覧）、/checklist del 名前
"""
import calendar
import json
import re
import time
from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant.dates import DIGITS, WEEKDAY
from assistant.feature import Feature
from assistant.runtime import RT, notify

SCHEMA = """
CREATE TABLE IF NOT EXISTS routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    rule TEXT NOT NULL,
    at TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS checklists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    items TEXT NOT NULL,
    checked TEXT NOT NULL DEFAULT '[]'
);
"""
MAX_ITEMS = 30
DEFAULT_TIME = "08:00"

_RULE = r"(?P<rule>毎日|平日|土日|週末|毎週(?P<weekday>[月火水木金土日])曜?日?|毎月(?P<day>\d{1,2})日|毎月末|月末)"
_CLOCK = r"(?:(?P<period>朝|午前|午後|夜|夕方)?(?P<hour>\d{1,2})(?:時(?:(?P<half>半)|(?P<minute>\d{1,2})分)?|:(?P<cminute>\d{2})))"
_ROUTINE = re.compile(
    rf"^{_RULE}の?\s*(?:{_CLOCK})?\s*に?\s*(?P<title>.+?)\s*(?:を|と|の)?\s*"
    r"(?:リマインド|通知|知らせて|教えて|お知らせ)(?:して|する)?(?:ください|下さい)?[。!！]*$"
)
_CHECKLIST_NEW = re.compile(r"^(?:チェックリスト|リスト作成)\s*(?P<name>[^:：\n]{1,30})[:：]\s*(?P<items>.+)$", re.DOTALL)
_CHECKLIST_SHOW = re.compile(r"^(?:チェックリスト\s*(?P<a>[^:：\n]{1,30})|(?P<b>[^:：\n\s]{1,30})リスト)(?:を?(?:見せて|表示|出して))?[。]*$")


def ensure():
    RT.db.ensure(SCHEMA)


# ── 周期 ───────────────────────────────────

def parse_routine(text):
    match = _ROUTINE.match(text.strip().translate(DIGITS))
    if not match:
        return None
    rule = match.group("rule")
    if match.group("weekday"):
        rule = f"weekly:{WEEKDAY.index(match.group('weekday'))}"
    elif match.group("day"):
        day = int(match.group("day"))
        if not 1 <= day <= 31:
            return None
        rule = f"monthly:{day}"
    else:
        rule = {"毎日": "daily", "平日": "weekdays", "土日": "weekends", "週末": "weekends",
                "毎月末": "month_end", "月末": "month_end"}[rule]

    at = DEFAULT_TIME
    if match.group("hour"):
        hour = int(match.group("hour"))
        minute = 30 if match.group("half") else int(match.group("minute") or match.group("cminute") or 0)
        if match.group("period") in ("午後", "夜", "夕方") and hour < 12:
            hour += 12
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        at = f"{hour:02d}:{minute:02d}"

    title = match.group("title").strip(" 、")
    return {"title": title[:60], "rule": rule, "at": at} if title else None


def due_on(rule: str, day: date) -> bool:
    if rule == "daily":
        return True
    if rule == "weekdays":
        return day.weekday() < 5
    if rule == "weekends":
        return day.weekday() >= 5
    if rule == "month_end":
        return day.day == calendar.monthrange(day.year, day.month)[1]
    kind, _, value = rule.partition(":")
    if kind == "weekly":
        return day.weekday() == int(value)
    if kind == "monthly":
        # 31日などがない月は月末に知らせる
        last = calendar.monthrange(day.year, day.month)[1]
        return day.day == min(int(value), last)
    return False


def rule_label(rule: str) -> str:
    fixed = {"daily": "毎日", "weekdays": "平日", "weekends": "土日", "month_end": "毎月末"}
    if rule in fixed:
        return fixed[rule]
    kind, _, value = rule.partition(":")
    return f"毎週{WEEKDAY[int(value)]}曜" if kind == "weekly" else f"毎月{value}日"


def routines():
    ensure()
    return RT.db.rows("SELECT * FROM routines ORDER BY at, id")


# ── チェックリスト ───────────────────────────

def checklist(name):
    ensure()
    rows = RT.db.rows("SELECT * FROM checklists WHERE name = ?", (name,))
    return rows[0] if rows else None


def checklist_message(row):
    items = json.loads(row["items"])
    checked = set(json.loads(row["checked"]))
    done = len(checked & set(range(len(items))))
    text = f"☑ {row['name']}（{done}/{len(items)}）" + ("\n🎉 全部そろいました！" if done == len(items) else "")
    rows = [[InlineKeyboardButton(("✅ " if i in checked else "⬜ ") + item, callback_data=f"as:routines:chk:{row['id']}:{i}")]
            for i, item in enumerate(items)]
    rows.append([InlineKeyboardButton("↺ リセット", callback_data=f"as:routines:reset:{row['id']}")])
    return text, InlineKeyboardMarkup(rows)


def save_checklist(name, raw_items):
    ensure()
    items = [i.strip(" ・-") for i in re.split(r"[、,，\n]+", raw_items) if i.strip(" ・-")][:MAX_ITEMS]
    if not items:
        return None
    RT.db.execute("INSERT INTO checklists (name, items, checked) VALUES (?, ?, '[]') "
                  "ON CONFLICT(name) DO UPDATE SET items = excluded.items, checked = '[]'",
                  (name, json.dumps(items, ensure_ascii=False)))
    return checklist(name)


# ── 処理 ───────────────────────────────────

async def handle(message, text) -> bool:
    s = text.strip()

    new_list = _CHECKLIST_NEW.match(s)
    if new_list:
        row = save_checklist(new_list.group("name").strip(), new_list.group("items"))
        if row is None:
            return False
        body, markup = checklist_message(row)
        await message.reply_text("✅ チェックリストを作りました。\n" + body, reply_markup=markup)
        return True

    routine = parse_routine(s)
    if routine:
        ensure()
        RT.db.execute("INSERT INTO routines (title, rule, at, created) VALUES (?, ?, ?, ?)",
                      (routine["title"], routine["rule"], routine["at"], time.time()))
        attached = "（同じ名前のチェックリストを付けます）" if checklist(routine["title"]) else ""
        await message.reply_text(f"🔔 {rule_label(routine['rule'])} {routine['at']} に「{routine['title']}」を知らせます。{attached}\n"
                                 "/routine で一覧、/routine del 番号 で削除")
        return True

    show = _CHECKLIST_SHOW.match(s)
    if show:
        row = checklist((show.group("a") or show.group("b")).strip())
        if row is None:
            return False
        body, markup = checklist_message(row)
        await message.reply_text(body, reply_markup=markup)
        return True

    return False


async def tick(now):
    current = now.strftime("%H:%M")
    today = now.date()
    for routine in routines():
        if routine["at"] != current or not due_on(routine["rule"], today):
            continue
        key = f"routine_last:{routine['id']}"
        if RT.db.get(key) == today.isoformat():
            continue
        RT.db.set(key, today.isoformat())
        row = checklist(routine["title"])
        if row:
            RT.db.execute("UPDATE checklists SET checked = '[]' WHERE id = ?", (row["id"],))
            body, markup = checklist_message(checklist(routine["title"]))
            await notify(f"🔔 {routine['title']}\n{body}", reply_markup=markup)
        else:
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("✅ やった", callback_data=f"as:routines:ack:{routine['id']}")]])
            await notify(f"🔔 {routine['title']}（{rule_label(routine['rule'])} {routine['at']}）", reply_markup=markup)


async def on_callback(query, payload):
    parts = payload.split(":")
    ensure()

    if parts[0] == "ack":
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("👍 おつかれさまです。")
        return

    if parts[0] in ("chk", "reset") and parts[1].isdigit():
        rows = RT.db.rows("SELECT * FROM checklists WHERE id = ?", (int(parts[1]),))
        if not rows:
            return
        row = rows[0]
        checked = set(json.loads(row["checked"]))
        if parts[0] == "reset":
            checked = set()
        elif len(parts) > 2 and parts[2].isdigit():
            checked ^= {int(parts[2])}
        RT.db.execute("UPDATE checklists SET checked = ? WHERE id = ?", (json.dumps(sorted(checked)), row["id"]))
        body, markup = checklist_message({**row, "checked": json.dumps(sorted(checked))})
        await query.edit_message_text(body, reply_markup=markup)


async def cmd_routine(update, context):
    args = list(context.args or []) if context else []
    rows = routines()
    if len(args) == 2 and args[0] == "del" and args[1].isdigit():
        index = int(args[1]) - 1
        if 0 <= index < len(rows):
            RT.db.execute("DELETE FROM routines WHERE id = ?", (rows[index]["id"],))
            await update.message.reply_text(f"🗑 削除しました: {rows[index]['title']}")
        else:
            await update.message.reply_text("その番号はありません。")
        return
    if not rows:
        await update.message.reply_text("🔔 定期リマインダーはありません。「毎週火曜の8時にゴミ出しをリマインド」のように送ってください。")
        return
    lines = ["🔔 定期リマインダー"] + [f"{i}. {rule_label(r['rule'])} {r['at']} {r['title']}" for i, r in enumerate(rows, 1)]
    await update.message.reply_text("\n".join(lines) + "\n\n/routine del 番号 で削除")


async def cmd_checklist(update, context):
    args = list(context.args or []) if context else []
    ensure()
    if len(args) >= 2 and args[0] == "del":
        name = " ".join(args[1:])
        cursor = RT.db.execute("DELETE FROM checklists WHERE name = ?", (name,))
        await update.message.reply_text(f"🗑 削除しました: {name}" if cursor.rowcount else "そのチェックリストはありません。")
        return
    rows = RT.db.rows("SELECT name, items FROM checklists ORDER BY name")
    if not rows:
        await update.message.reply_text("☑ チェックリストはありません。「チェックリスト 旅行の持ち物: 充電器、歯ブラシ」のように作れます。")
        return
    lines = ["☑ チェックリスト"] + [f"・{r['name']}（{len(json.loads(r['items']))}項目）" for r in rows]
    await update.message.reply_text("\n".join(lines) + "\n\n「〇〇リスト」で表示、/checklist del 名前 で削除")


FEATURE = Feature(
    name="routines",
    handle=handle,
    on_callback=on_callback,
    tick=tick,
    keep_markup=True,
    commands={"routine": cmd_routine, "checklist": cmd_checklist},
    voice_actions=("ack", "chk", "reset"),
    help="定期リマインダー: 「毎週火曜の8時にゴミ出しをリマインド」。チェックリスト: 「チェックリスト 旅行の持ち物: 充電器、歯ブラシ」",
)
