"""気になるキーワードのニュースと論文を巡回し、日本語の3行要約で届ける。

- /topic add キーワード（arXiv、Hacker News、GitHubを巡回）、/topic list、/topic del 番号
- /feed add URL（RSS/Atom。登録キーワードを含む記事だけ）、/feed list、/feed del 番号
- 毎日12:00（/times news_digest で変更）に新しいものだけを届ける。「ニュース」「ダイジェスト」で今すぐ
- 各記事の [📌 保存] ボタンでメモ（~/agent/notes）に保存。[🙅 興味なし] で似た記事を後回しに
- 保存した記事・興味なしの記事のタイトルの言葉を覚え、好みに近い記事を先に届ける（⭐ 印）。/newslikes で確認・リセット
要約はローカルLLM。送る先は各サービスの検索（キーワードだけ）。
"""
import asyncio
import json
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from assistant import llm, notes, sources
from assistant.feature import DailyJob, Feature
from assistant.runtime import RT, notify

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (id INTEGER PRIMARY KEY AUTOINCREMENT, keyword TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS feeds (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS news_likes (word TEXT PRIMARY KEY, weight REAL NOT NULL);
CREATE TABLE IF NOT EXISTS news_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL,
    summary TEXT,
    created REAL NOT NULL
);
"""
PER_SOURCE = 3
MAX_ITEMS = 12
MAX_TOPICS = 20
KEEP_DAYS = 60
_NOW_WORDS = re.compile(r"^(?:ニュース|ダイジェスト|論文|新着)(?:を?(?:見せて|教えて|ちょうだい|まとめて))?[。!！?？]*$")


MAX_LIKE_WORDS = 300
_EN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]{2,}")
_JA_WORD = re.compile(r"[ァ-ヴー]{3,}|[一-龠々]{2,}")
_STOP = {"the", "and", "for", "with", "from", "into", "using", "via", "new", "how", "what", "why", "your", "you",
         "are", "its", "this", "that", "show", "ask", "towards", "based", "paper", "github", "com", "www"}


def ensure():
    RT.db.ensure(SCHEMA)


# ── 好み（保存・興味なしから覚える） ───────────────────────

def words(title: str) -> set[str]:
    english = {w.lower().strip(".-") for w in _EN_WORD.findall(title)}
    return {w for w in english if len(w) >= 3 and w not in _STOP} | set(_JA_WORD.findall(title))


def learn(item, delta: float):
    """記事のタイトルの言葉の重みを増やす（保存 +1、興味なし -1）。"""

    ensure()
    for word in words(item["title"]):
        RT.db.execute("INSERT INTO news_likes (word, weight) VALUES (?, ?) "
                      "ON CONFLICT(word) DO UPDATE SET weight = weight + excluded.weight", (word, delta))
    # 多くなりすぎたら、重みの小さい（0に近い）言葉から消す
    RT.db.execute("DELETE FROM news_likes WHERE word NOT IN "
                  "(SELECT word FROM news_likes ORDER BY ABS(weight) DESC LIMIT ?)", (MAX_LIKE_WORDS,))


def score(item, likes=None) -> float:
    likes = likes if likes is not None else {r["word"]: r["weight"] for r in RT.db.rows("SELECT * FROM news_likes")}
    return sum(likes.get(word, 0) for word in words(item["title"]))


def topics():
    ensure()
    return RT.db.rows("SELECT * FROM topics ORDER BY id")


def feeds():
    ensure()
    return RT.db.rows("SELECT * FROM feeds ORDER BY id")


def summarize_item(item) -> str:
    try:
        return llm.ask_text(
            "次の記事（または論文、リポジトリ）の要点を日本語で3行にまとめてください。"
            "各行は「・」で始め、専門用語は残してかまいません。\n\n"
            f"タイトル: {item['title']}\n出典: {item['source']}\n内容: {item['text'][:3000]}"
        )[:600]
    except llm.LLMError:
        return f"・{item['text'][:150]}" if item["text"] else "・（要約できませんでした）"


def collect(fetchers=None):
    """新しい記事を集める（既に届けたものは除く）。[(キーワード, 記事)] を返す。"""

    ensure()
    fetchers = fetchers or {
        "arxiv": lambda k: sources.arxiv(k, PER_SOURCE),
        "hn": lambda k: sources.hackernews(k, PER_SOURCE),
        "github": lambda k: sources.github(k, PER_SOURCE, today=RT.now().date()),
    }
    keywords = [t["keyword"] for t in topics()]
    found, errors, seen = [], [], set()

    for keyword in keywords:
        for name, fetch in fetchers.items():
            try:
                items = fetch(keyword)
            except sources.SourceError as e:
                errors.append(str(e))
                continue
            found += [(keyword, item) for item in items]

    for row in feeds():
        try:
            found += [("フィード", item) for item in sources.feed(row["url"], keywords, PER_SOURCE)]
        except sources.SourceError as e:
            errors.append(str(e))

    fresh = []
    for keyword, item in found:
        if item["id"] in seen or RT.db.rows("SELECT 1 FROM news_items WHERE item_key = ?", (item["id"],)):
            continue
        seen.add(item["id"])
        fresh.append((keyword, item))

    # 好みに近いものを先に（同じ点数なら集めた順のまま）。興味なしに近いものは後ろへ
    likes = {r["word"]: r["weight"] for r in RT.db.rows("SELECT * FROM news_likes")}
    fresh.sort(key=lambda pair: -score(pair[1], likes))
    return fresh[:MAX_ITEMS], sorted(set(errors))


def record(item, summary) -> int:
    cursor = RT.db.execute("INSERT OR IGNORE INTO news_items (item_key, data, summary, created) VALUES (?, ?, ?, ?)",
                           (item["id"], json.dumps(item, ensure_ascii=False), summary, time.time()))
    RT.db.execute("DELETE FROM news_items WHERE created < ?", (time.time() - KEEP_DAYS * 86400,))
    return cursor.lastrowid


async def digest(send):
    """集めて要約し、send(text, markup) で1件ずつ送る。送った件数を返す。"""

    if not topics():
        await send("📰 キーワードが未登録です。/topic add LLM のように登録してください。", None)
        return 0

    fresh, errors = await asyncio.to_thread(collect)

    if not fresh:
        text = "📰 新しい記事はありませんでした。"
        if errors:
            text += "\n（取得できなかった所: " + "、".join(errors) + "）"
        await send(text, None)
        return 0

    await send(f"📰 新着 {len(fresh)}件（キーワード: {'、'.join(t['keyword'] for t in topics())}）", None)

    likes = {r["word"]: r["weight"] for r in RT.db.rows("SELECT * FROM news_likes")}
    for keyword, item in fresh:
        summary = await asyncio.to_thread(summarize_item, item)
        item_id = record(item, summary)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("📌 保存", callback_data=f"as:news:save:{item_id}"),
                                        InlineKeyboardButton("🙅 興味なし", callback_data=f"as:news:skip:{item_id}")]])
        star = "⭐ " if score(item, likes) > 0 else ""
        await send(f"{star}【{item['source']}｜{keyword}】{item['title']}\n{summary}\n{item['url']}", markup)

    if errors:
        await send("（取得できなかった所: " + "、".join(errors) + "）", None)
    return len(fresh)


async def daily_digest():
    if topics():
        await digest(lambda text, markup: notify(text, reply_markup=markup))


async def handle(message, text) -> bool:
    if not _NOW_WORDS.match(text.strip()):
        return False
    await message.reply_text("⏳ ニュースと論文を集めています。")
    await digest(lambda t, markup: message.reply_text(t, reply_markup=markup))
    return True


async def on_callback(query, payload):
    action, _, value = payload.partition(":")
    if action not in ("save", "skip") or not value.isdigit():
        return
    ensure()
    rows = RT.db.rows("SELECT * FROM news_items WHERE id = ?", (int(value),))
    if not rows:
        await query.message.reply_text("この記事は古くなって消えています。")
        return
    item = json.loads(rows[0]["data"])
    if action == "skip":
        learn(item, -1)
        await query.message.reply_text("🙅 覚えました。似た記事は後回しにします。")
        return
    learn(item, 1)
    summary = [line.lstrip("・ ").strip() for line in (rows[0]["summary"] or "").splitlines() if line.strip()][:3]
    result = {"title": item["title"][:100], "summary": summary or [item["text"][:100]], "tags": [item["source"]]}
    saved = await asyncio.to_thread(notes.save, result, item["text"], item["url"])
    await query.message.reply_text(f"💾 メモに保存しました: {saved['path'].name}")


def _manage(table, column, label, args, validate=None):
    ensure()
    rows = RT.db.rows(f"SELECT * FROM {table} ORDER BY id")
    if len(args) >= 2 and args[0] == "add":
        value = " ".join(args[1:]).strip()[:200]
        if validate and not validate(value):
            return f"⚠️ {label}として使えません: {value}"
        if table == "topics" and len(rows) >= MAX_TOPICS:
            return f"⚠️ 登録は{MAX_TOPICS}件までです。"
        RT.db.execute(f"INSERT OR IGNORE INTO {table} ({column}) VALUES (?)", (value,))
        return f"✅ {label}を追加しました: {value}"
    if len(args) == 2 and args[0] == "del" and args[1].isdigit():
        index = int(args[1]) - 1
        if 0 <= index < len(rows):
            RT.db.execute(f"DELETE FROM {table} WHERE id = ?", (rows[index]["id"],))
            return f"🗑 削除しました: {rows[index][column]}"
        return "その番号はありません。"
    if not rows:
        return f"{label}は未登録です。"
    return f"{label}の一覧:\n" + "\n".join(f"{i}. {r[column]}" for i, r in enumerate(rows, 1))


async def cmd_newslikes(update, context):
    """/newslikes で覚えた好みを表示、/newslikes reset で忘れる。"""

    ensure()
    if context and context.args and context.args[0].lower() == "reset":
        RT.db.execute("DELETE FROM news_likes")
        await update.message.reply_text("📰 ニュースの好みを忘れました。")
        return
    liked = RT.db.rows("SELECT * FROM news_likes WHERE weight > 0 ORDER BY weight DESC LIMIT 10")
    disliked = RT.db.rows("SELECT * FROM news_likes WHERE weight < 0 ORDER BY weight LIMIT 5")
    if not liked and not disliked:
        await update.message.reply_text("📰 まだ好みを覚えていません。記事の [📌 保存] [🙅 興味なし] で覚えます。")
        return
    lines = ["📰 覚えた好み（/newslikes reset で忘れる）"]
    if liked:
        lines.append("⭐ 優先: " + "、".join(r["word"] for r in liked))
    if disliked:
        lines.append("🙅 後回し: " + "、".join(r["word"] for r in disliked))
    await update.message.reply_text("\n".join(lines))


async def cmd_topic(update, context):
    args = list(context.args or []) if context else []
    text = _manage("topics", "keyword", "キーワード", args)
    if not args:
        text += "\n\n使い方: /topic add キーワード、/topic del 番号"
    await update.message.reply_text(text)


async def cmd_feed(update, context):
    args = list(context.args or []) if context else []
    text = _manage("feeds", "url", "フィード", args, validate=lambda u: u.startswith(("https://", "http://")))
    if not args:
        text += "\n\n使い方: /feed add URL、/feed del 番号（登録キーワードを含む記事だけ届けます）"
    await update.message.reply_text(text)


FEATURE = Feature(
    name="news",
    handle=handle,
    on_callback=on_callback,
    commands={"topic": cmd_topic, "feed": cmd_feed, "newslikes": cmd_newslikes},
    jobs=[DailyJob("news_digest", "news_digest_time", "12:00", daily_digest)],
    voice_actions=("save", "skip"),
    help="ニュース: /topic add キーワード で arXiv・Hacker News・GitHub を巡回、毎日12時に3行要約。「ニュース」で今すぐ",
)
