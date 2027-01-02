"""支出の記録。「ランチ 950円」と送るだけで記帳し、月ごとに集計する。レシートの写真も読む。

- 「ランチ 950円」「昨日 タクシー 1,800円 カード」「¥1200 書籍」→ 記録（分類は言葉から自動）。[↩️ 取り消す]
- 「今月の支出」「先月の支出」/expenses [YYYY-MM] → 分類ごとの合計と大きい支出
- /expenses csv [YYYY-MM] → ~/agent/expenses/YYYY-MM.csv に書き出し（Numbers や Excel で開ける）
- 毎月1日9:00に先月の集計を送る
- レシートの写真 → macOSのVisionで文字を読み、店名と合計を出して [✅ 記録] で確認してから記録
金額は正確さが要るので、LLMを使わずルールで読む。
"""
import asyncio
import csv
import re
import time
from datetime import date, timedelta
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant.dates import DIGITS
from assistant.feature import DailyJob, Feature
from assistant.runtime import RT, helper_available, notify

SCHEMA = """
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    item TEXT NOT NULL,
    amount INTEGER NOT NULL,
    category TEXT NOT NULL,
    method TEXT,
    created REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS expenses_day ON expenses (day);
"""
MAX_AMOUNT = 10_000_000
_METHOD = r"(?P<method>現金|カード|クレカ|クレジット|PayPay|ペイペイ|Suica|スイカ|電子マネー|QR)"
_WHEN = r"(?:(?P<when>今日|昨日|きのう|おととい|一昨日|\d{1,2}月\d{1,2}日|\d{1,2}/\d{1,2})[のに]?\s*)?"
_AMOUNT = r"(?:¥|￥)?\s*(?P<amount>\d{1,3}(?:,\d{3})+|\d{1,8})\s*(?:円)?"
_ITEM = r"(?P<item>[^\d\s¥￥円、,。]{1,20}?)"
_PATTERNS = [
    re.compile(rf"^{_WHEN}{_ITEM}\s*(?:で|に)?\s*{_AMOUNT}\s*(?:{_METHOD})?\s*(?:使った|払った|支払い|かかった)?[。!！]*$"),
    re.compile(rf"^{_WHEN}{_AMOUNT}\s*(?:{_METHOD})?\s*{_ITEM}\s*(?:{_METHOD.replace('method', 'method2')})?[。!！]*$"),
]
_SUMMARY = re.compile(r"^(?P<which>今月|先月|\d{1,2}月)の(?:支出|出費|家計簿)(?:を?(?:教えて|見せて|まとめて))?[。?？]*$")

CATEGORIES = [
    ("食費", r"ランチ|昼|夕食|夜ご飯|晩ご飯|ディナー|朝食|朝ご飯|カフェ|コーヒー|スタバ|コンビニ|スーパー|ファミリーマート|ファミマ|セブン|ローソン|弁当|飲み|居酒屋|外食|食材|パン|マック"),
    ("交通", r"電車|タクシー|バス|ガソリン|駐車|新幹線|suica|スイカ|交通|高速|飛行機"),
    ("日用品", r"ドラッグ|日用品|洗剤|ティッシュ|シャンプー|ダイソー|100均|ホームセンター"),
    ("娯楽", r"映画|ゲーム|本|書籍|漫画|マンガ|カラオケ|ライブ|チケット|サブスク"),
    ("通信", r"携帯|スマホ|ネット|通信|wi-?fi"),
    ("医療", r"病院|薬|クリニック|歯医者|診察|薬局"),
    ("衣服", r"服|靴|ユニクロ|gu|衣類|美容院|散髪"),
    ("光熱費", r"電気|ガス|水道"),
    ("住居", r"家賃|管理費|更新料"),
]


def ensure():
    RT.db.ensure(SCHEMA)


def categorize(item: str) -> str:
    lower = item.lower()
    return next((name for name, pattern in CATEGORIES if re.search(pattern, lower)), "その他")


def _day(when, today):
    if not when or when == "今日":
        return today
    if when in ("昨日", "きのう"):
        return today - timedelta(days=1)
    if when in ("おととい", "一昨日"):
        return today - timedelta(days=2)
    month, day = (int(x) for x in re.split(r"[月日/]", when)[:2])
    candidate = date(today.year, month, day)
    return candidate if candidate <= today else date(today.year - 1, month, day)


def parse_expense(text: str, today: date):
    s = text.strip().translate(DIGITS)
    if len(s) > 60:
        return None
    for index, pattern in enumerate(_PATTERNS):
        match = pattern.match(s)
        if not match:
            continue
        # 金額が先の形は「円」か「¥」がある時だけ（「3番終わった」を3円と読まない）
        if index == 1 and not re.search(r"円|¥|￥", s):
            return None
        amount = int(match.group("amount").replace(",", ""))
        item = match.group("item").strip()
        if not 0 < amount <= MAX_AMOUNT or not item:
            return None
        try:
            day = _day(match.group("when"), today)
        except ValueError:
            return None
        groups = match.groupdict()
        method = groups.get("method") or groups.get("method2")
        return {"day": day, "item": item, "amount": amount, "category": categorize(item), "method": method}
    return None


def add(expense) -> int:
    ensure()
    cursor = RT.db.execute(
        "INSERT INTO expenses (day, item, amount, category, method, created) VALUES (?, ?, ?, ?, ?, ?)",
        (expense["day"].isoformat(), expense["item"], expense["amount"], expense["category"], expense["method"], time.time()))
    return cursor.lastrowid


def month_rows(year, month):
    ensure()
    prefix = f"{year:04d}-{month:02d}-"
    return RT.db.rows("SELECT * FROM expenses WHERE deleted = 0 AND day LIKE ? ORDER BY day, id", (prefix + "%",))


def month_total(year, month):
    return sum(r["amount"] for r in month_rows(year, month))


def summary_text(year, month):
    rows = month_rows(year, month)
    if not rows:
        return f"💴 {year}年{month}月の支出の記録はありません。"
    total = sum(r["amount"] for r in rows)
    by_category = {}
    for r in rows:
        by_category[r["category"]] = by_category.get(r["category"], 0) + r["amount"]
    lines = [f"💴 {year}年{month}月の支出: {total:,}円（{len(rows)}件）"]
    for name, amount in sorted(by_category.items(), key=lambda x: -x[1]):
        lines.append(f"・{name}: {amount:,}円（{amount * 100 // total}%）")
    top = sorted(rows, key=lambda r: -r["amount"])[:3]
    lines.append("\n大きい支出: " + "、".join(f"{r['item']} {r['amount']:,}円" for r in top))
    return "\n".join(lines)


def export_csv(year, month) -> Path:
    directory = Path.home() / "agent" / "expenses"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{year:04d}-{month:02d}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as handle:  # Excelで文字化けしないようBOM付き
        writer = csv.writer(handle)
        writer.writerow(["日付", "内容", "金額", "分類", "支払い方法"])
        for r in month_rows(year, month):
            writer.writerow([r["day"], r["item"], r["amount"], r["category"], r["method"] or ""])
    return path


def _month_of(which, today):
    if which == "今月":
        return today.year, today.month
    if which == "先月":
        last = today.replace(day=1) - timedelta(days=1)
        return last.year, last.month
    month = int(which.rstrip("月"))
    return (today.year if month <= today.month else today.year - 1), month


def _recorded_text(expense, expense_id):
    today = RT.now().date()
    total = month_total(today.year, today.month)
    method = f"、{expense['method']}" if expense["method"] else ""
    return (f"💴 記録しました: {expense['item']} {expense['amount']:,}円（{expense['category']}{method}）"
            f"\n今月の合計: {total:,}円")


def _undo(expense_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ 取り消す", callback_data=f"as:expenses:undo:{expense_id}")]])


# ── レシート ─────────────────────────────────

_TOTAL_WORDS = re.compile(r"合計|お会計|総計|お買上|お買い上げ|ご請求|小計")


def parse_receipt(lines):
    """レシートの文字から店名と合計を推定する。読めなければ None。"""

    normalized = [line.translate(DIGITS).replace(" ", "") for line in lines]
    money = r"[¥￥]?(\d{1,3}(?:,\d{3})+|\d{2,7})円?"
    amounts = []
    for i, line in enumerate(normalized):
        if _TOTAL_WORDS.search(line) and "小計" not in line:
            # 合計の行の金額。行に金額がなければ次の行（「合計」と金額が別の行に読まれた時）
            found = re.findall(money, line) or (re.findall(money, normalized[i + 1]) if i + 1 < len(normalized) else [])
            if found:
                amounts = [int(found[-1].replace(",", ""))]
                break
    if not amounts:
        # 合計の行が読めない時は、¥の付いた金額の最大
        amounts = [int(a.replace(",", "")) for line in normalized for a in re.findall(r"[¥￥](\d{1,3}(?:,\d{3})+|\d{2,7})", line)]
    if not amounts:
        return None
    store = next((line.strip() for line in lines if len(line.strip()) >= 2 and not re.search(r"\d{3,}", line)), "レシート")
    valid = [a for a in amounts if a <= MAX_AMOUNT]
    return {"item": store[:20], "amount": max(valid)} if valid else None


async def handle_photo(message, path) -> bool:
    if not helper_available():
        await message.reply_text("📷 レシートの読み取りには agent-helper（macos/agent_helper.swift）が必要です。")
        return True
    try:
        lines = await asyncio.to_thread(RT.helper.ocr, path)
    except Exception as e:
        await message.reply_text(f"⚠️ 写真の文字を読めませんでした: {e}")
        return True
    receipt = parse_receipt(lines)
    if receipt is None:
        await message.reply_text("📷 レシートの合計金額を読み取れませんでした。「店名 金額円」と文字で送ってください。")
        return True
    today = RT.now().date()
    pending = {"day": today.isoformat(), "item": receipt["item"], "amount": receipt["amount"],
               "category": categorize(receipt["item"]), "method": None, "at": time.time()}
    import json
    RT.db.set("expense_pending", json.dumps(pending, ensure_ascii=False))
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("✅ 記録", callback_data="as:expenses:receipt"),
                                    InlineKeyboardButton("🚫 やめる", callback_data="as:expenses:cancel")]])
    await message.reply_text(f"🧾 {receipt['item']} {receipt['amount']:,}円（{pending['category']}）で記録しますか？\n"
                             "違う時は「やめる」を押して、「店名 金額円」と送ってください。", reply_markup=markup)
    return True


# ── 会話 ───────────────────────────────────

async def handle(message, text) -> bool:
    today = RT.now().date()
    s = text.strip().translate(DIGITS)

    summary = _SUMMARY.match(s)
    if summary:
        year, month = _month_of(summary.group("which"), today)
        await message.reply_text(summary_text(year, month))
        return True

    expense = parse_expense(s, today)
    if expense:
        expense_id = add(expense)
        await message.reply_text(_recorded_text(expense, expense_id), reply_markup=_undo(expense_id))
        return True
    return False


async def on_callback(query, payload):
    import json
    ensure()
    action, _, value = payload.partition(":")
    if action == "undo" and value.isdigit():
        cursor = RT.db.execute("UPDATE expenses SET deleted = 1 WHERE id = ? AND deleted = 0", (int(value),))
        await query.message.reply_text("↩️ 取り消しました。" if cursor.rowcount else "取り消せませんでした。")
        return
    if action in ("receipt", "cancel"):
        raw = RT.db.get("expense_pending")
        RT.db.delete("expense_pending")
        if action == "cancel" or not raw:
            await query.message.reply_text("🚫 記録しませんでした。" if action == "cancel" else "記録できる内容がありません。")
            return
        data = json.loads(raw)
        if time.time() - data["at"] > 3600:
            await query.message.reply_text("⌛ 時間がたったため記録しませんでした。もう一度写真を送ってください。")
            return
        expense = {**data, "day": date.fromisoformat(data["day"])}
        expense_id = add(expense)
        await query.message.reply_text(_recorded_text(expense, expense_id), reply_markup=_undo(expense_id))


async def monthly_summary():
    today = RT.now().date()
    if today.day != 1:
        return
    last = today - timedelta(days=1)
    if month_rows(last.year, last.month):
        await notify(summary_text(last.year, last.month))


async def cmd_expenses(update, context):
    args = list(context.args or []) if context else []
    today = RT.now().date()
    year, month = today.year, today.month
    target = next((a for a in args if re.fullmatch(r"\d{4}-\d{2}", a)), None)
    if target:
        year, month = int(target[:4]), int(target[5:])
    if args and args[0] == "csv":
        path = await asyncio.to_thread(export_csv, year, month)
        await update.message.reply_text(f"📄 書き出しました: {path}")
        return
    await update.message.reply_text(summary_text(year, month))


FEATURE = Feature(
    name="expenses",
    handle=handle,
    handle_photo=handle_photo,
    on_callback=on_callback,
    commands={"expenses": cmd_expenses},
    jobs=[DailyJob("monthly_expenses", "monthly_expenses_time", "09:00", monthly_summary)],
    voice_actions=("undo", "receipt", "cancel"),
    help="支出: 「ランチ 950円」で記録、レシートの写真も可。「今月の支出」で集計、/expenses csv で書き出し",
)
