"""URLやメモを投げ込むと、要点とタグをまとめてMarkdownに保存する。保存したメモの検索。

- URLだけのメッセージ、またはURL＋「要約」「まとめて」「保存」「メモ」→ ページを取得して要約・保存
- 「メモ: 文章」（音声なら「メモ、〜」。短い一言はそのまま保存）、改行を含む300文字以上の文章、800文字以上の文章 → 要約・保存
- 「メモ検索 キーワード」「〇〇のメモを探して」/notes キーワード → 検索
URLに「開いて」などが付いている時は、今までどおりブラウザで開く処理へ回す。
"""
import asyncio
import re

from assistant import notes, web
from assistant.feature import Feature
from assistant.runtime import RT

LONG_TEXT = 300         # 改行を含む長文（貼り付けた文章）
VERY_LONG_TEXT = 800    # 改行がなくてもメモとみなす長さ（音声の長い指示を取り違えないよう大きめ）
SHORT_MEMO = 20         # これより短い「メモ、〜」は要約せずに保存する
_SAVE_WORDS = re.compile(r"要約|まとめ|保存|メモ|記録|読んで")
_OPEN_WORDS = re.compile(r"開いて|開く|ひらいて|表示して|見せて")
_MEMO = re.compile(r"^(?:メモ|memo|覚え書き)(?:して)?[:：、,\s]\s*(?P<body>.+)$", re.DOTALL | re.IGNORECASE)
_SEARCH = re.compile(r"^(?:メモ検索|ノート検索)[:：\s]\s*(?P<q>.{1,60})$|^(?P<q2>.{1,40}?)の(?:メモ|ノート)を?(?:探して|検索して|見せて)[。?？]*$")


async def _save_and_reply(message, body, title_hint="", url=None):
    result = await asyncio.to_thread(notes.summarize, body, title_hint)
    saved = await asyncio.to_thread(notes.save, result, body, url)
    await message.reply_text(notes.format_result(result, url) + f"\n\n💾 保存しました: {saved['path'].name}")


async def handle(message, text) -> bool:
    s = text.strip()

    search = _SEARCH.match(s)
    if search:
        query = (search.group("q") or search.group("q2")).strip()
        await message.reply_text(search_text(query))
        return True

    urls = web.URL.findall(s)
    if urls:
        rest = web.URL.sub("", s).strip()
        if _OPEN_WORDS.search(rest) or (rest and not _SAVE_WORDS.search(rest)):
            return False
        await message.reply_text("⏳ ページを読んで要約しています。")
        try:
            title, body, final = await asyncio.to_thread(web.fetch, urls[0])
        except web.FetchError as e:
            await message.reply_text(f"⚠️ {e}")
            return True
        await _save_and_reply(message, body, title, final)
        return True

    memo = _MEMO.match(s)
    if memo or (len(s) >= LONG_TEXT and "\n" in s) or len(s) >= VERY_LONG_TEXT:
        body = memo.group("body").strip() if memo else s
        if len(body) < SHORT_MEMO:
            # 「メモ、明日は傘を持っていく」のような短い一言は、要約せずそのまま保存する（音声で多い）
            saved = await asyncio.to_thread(notes.save, {"title": body[:40], "summary": [body], "tags": ["メモ"]}, body)
            await message.reply_text(f"📝 メモしました: {body}\n💾 {saved['path'].name}（「メモ検索 キーワード」で探せます）")
            return True
        await message.reply_text("⏳ 要約しています。")
        await _save_and_reply(message, body)
        return True

    return False


def search_text(query: str) -> str:
    hits = notes.search(query)
    if not hits:
        return f"🔎 「{query}」のメモは見つかりませんでした。"
    lines = [f"🔎 「{query}」のメモ（{len(hits)}件）"]
    for hit in hits:
        first = hit["summary"].splitlines()[0] if hit["summary"] else ""
        lines.append(f"\n📌 {hit['title']}\n・{first}" + (f"\n{hit['url']}" if hit["url"] else ""))
    return "\n".join(lines)


async def cmd_notes(update, context):
    query = " ".join(context.args).strip() if context and context.args else ""
    if not query:
        await update.message.reply_text(f"使い方: /notes キーワード（保存先: {notes.notes_dir()}）")
        return
    await update.message.reply_text(search_text(query))


FEATURE = Feature(
    name="notes",
    handle=handle,
    commands={"notes": cmd_notes},
    help="メモ: URLや長文を送ると要点3行とタグを付けて保存（~/agent/notes）。「メモ検索 キーワード」で検索",
)
