"""情報収集（URL・メモの要約と保存、ニュースと論文の巡回）のテスト。通信とLLMはモックする。"""
import asyncio
import json
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import assistant
from assistant import llm, notes, sources, web
from assistant.features import news
from assistant.features import notes as notes_feature
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
NOW = datetime(2027, 1, 6, 12, 0, tzinfo=JST)


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(RT, "clock", lambda: NOW)
    monkeypatch.setattr(RT, "allowed", frozenset({111}))


@pytest.fixture
def fake_llm(monkeypatch):
    def ask_json(prompt, model=None):
        return {"title": "LLMの記事", "summary": ["要点1", "要点2", "要点3"], "tags": ["AI", "#LLM", "ローカル"]}

    monkeypatch.setattr(llm, "ask_json", ask_json)
    monkeypatch.setattr(llm, "ask_text", lambda prompt, model=None, temperature=0.3: "・一つ目\n・二つ目\n・三つ目")


def _public(host, port):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _private(host, port):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", port))]


def _say(text):
    message = SimpleNamespace(reply_text=AsyncMock())
    handled = asyncio.run(assistant.handle(message, text))
    return handled, [c.args[0] for c in message.reply_text.call_args_list], message


# ── Webページ ─────────────────────────────────

HTML = """<html><head><title>ローカルLLMの最新動向</title><style>.x{}</style></head>
<body><nav>ホーム | 記事一覧 | ログイン</nav><article><h1>見出し</h1>
<p>ローカルで動く大規模言語モデルが、ここ一年で急速に実用的になってきました。</p>
<p>特にメモリの少ないパソコンでも動く小さなモデルが増えています。</p>
<script>var tracking = 1;</script></article><footer>© 2027</footer></body></html>"""


def test_extract_drops_menus_and_scripts():
    title, body = web.extract(HTML)
    assert title == "ローカルLLMの最新動向"
    assert "急速に実用的" in body and "tracking" not in body and "ログイン" not in body


@pytest.mark.parametrize("url", ["http://localhost/x", "http://192.168.1.1/", "file:///etc/passwd", "ftp://x.com/"])
def test_private_or_bad_urls_are_refused(url):
    resolve = _private if "192" in url or "localhost" in url else _public
    assert not web.is_public_url(url, resolve)


def _response(url="https://example.com/a", kind="text/html; charset=utf-8", text=HTML, status=200):
    request = httpx.Request("GET", url)
    return httpx.Response(status, headers={"content-type": kind}, text=text, request=request)


def test_fetch_public_page():
    title, body, final = web.fetch("https://example.com/a", client_get=lambda u: _response(), resolve=_public)
    assert title == "ローカルLLMの最新動向" and "小さなモデル" in body


def test_fetch_refuses_redirect_to_private():
    def resolve(host, port):
        return _private(host, port) if host == "internal.example" else _public(host, port)

    with pytest.raises(web.FetchError, match="転送先"):
        web.fetch("https://example.com/a", client_get=lambda u: _response(url="https://internal.example/x"),
                  resolve=resolve)


def test_fetch_refuses_non_text_and_errors():
    with pytest.raises(web.FetchError, match="文章のページではありません"):
        web.fetch("https://example.com/a.pdf", client_get=lambda u: _response(kind="application/pdf"), resolve=_public)
    with pytest.raises(web.FetchError, match="取得できませんでした"):
        web.fetch("https://example.com/a", client_get=lambda u: _response(status=404), resolve=_public)


# ── 要約と保存 ─────────────────────────────────

def test_summarize_and_save_markdown(fake_llm):
    result = notes.summarize("本文" * 50, "元タイトル")
    assert result["summary"] == ["要点1", "要点2", "要点3"] and result["tags"] == ["AI", "LLM", "ローカル"]

    saved = notes.save(result, "本文です", "https://example.com/a")
    text = saved["path"].read_text(encoding="utf-8")
    assert saved["path"].parts[-3:-1] == ("2027", "01")
    assert 'title: "LLMの記事"' in text and "- 要点1" in text and "#ローカル" in text and "https://example.com/a" in text

    assert notes.search("ローカル")[0]["title"] == "LLMの記事"
    assert notes.search("LLM 要点2")[0]["url"] == "https://example.com/a"
    assert notes.search("存在しない") == []


def test_summarize_without_llm_uses_first_sentences(monkeypatch):
    def broken(prompt, model=None):
        raise llm.LLMError("x")
    monkeypatch.setattr(llm, "ask_json", broken)
    result = notes.summarize("最初の文はこれです。二つ目の文もあります。三つ目の文で終わります。四つ目。", "題")
    assert result["summary"][0] == "最初の文はこれです。" and result["tags"] == []


def test_url_message_is_summarized_and_saved(fake_llm, monkeypatch):
    monkeypatch.setattr(web, "fetch", lambda url: ("題", "本文" * 100, url))
    handled, replies, _ = _say("https://example.com/article")
    assert handled and "要約しています" in replies[0]
    assert "📌 LLMの記事" in replies[-1] and "保存しました" in replies[-1]


def test_url_with_open_request_goes_to_normal_flow(fake_llm):
    handled, _, _ = _say("https://example.com を開いて")
    assert handled is False
    handled, _, _ = _say("https://example.com のログイン画面でエラー")  # 要約の合図がない
    assert handled is False


def test_url_fetch_error_is_reported(fake_llm, monkeypatch):
    def broken(url):
        raise web.FetchError("このURLは取得できません（自宅のネットワーク内や不正なURL）")
    monkeypatch.setattr(web, "fetch", broken)
    handled, replies, _ = _say("http://192.168.1.1 を要約して")
    assert "取得できません" in replies[-1]


def test_memo_prefix_and_long_pasted_text(fake_llm):
    handled, replies, _ = _say("メモ、明日の会議では予算の件と採用の件を話す。資料は共有フォルダにある。")
    assert handled and "保存しました" in replies[-1]

    pasted = "議事録\n" + "決定事項があります。" * 40
    handled, replies, _ = _say(pasted)
    assert handled and "保存しました" in replies[-1]


def test_long_spoken_instruction_is_not_saved(fake_llm):
    spoken = "画面のスクショを撮ってからSafariを開いて" * 12  # 改行なし、800文字未満
    handled, _, _ = _say(spoken)
    assert handled is False


def test_note_search_message(fake_llm):
    notes.save(notes.summarize("x" * 100, ""), "x", None)
    handled, replies, _ = _say("LLMのメモを探して")
    assert handled and "LLMの記事" in replies[0]
    handled, replies, _ = _say("メモ検索 関係ない語")
    assert "見つかりませんでした" in replies[0]


# ── 取得元 ───────────────────────────────────

ARXIV = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>http://arxiv.org/abs/2701.00001v1</id><title>Small   Language Models</title>
<summary>We study <b>small</b> models.</summary></entry></feed>"""


def test_arxiv_parsing():
    items = sources.arxiv("LLM", get=lambda url, params=None, accept_json=True: ARXIV)
    assert items == [{"id": "arxiv:2701.00001v1", "source": "arXiv", "title": "Small Language Models",
                      "url": "http://arxiv.org/abs/2701.00001v1", "text": "We study small models."}]


def test_hn_and_github_parsing():
    hn = sources.hackernews("rust", get=lambda url, params=None, accept_json=True: {"hits": [
        {"objectID": "1", "title": "Rust 2027", "url": "https://r.example", "story_text": None},
        {"objectID": "2", "title": None}]})
    assert [i["title"] for i in hn] == ["Rust 2027"]

    calls = []
    gh = sources.github("agent", today=NOW.date(), get=lambda url, params=None, accept_json=True: calls.append(params) or {
        "items": [{"full_name": "a/b", "html_url": "https://github.com/a/b", "stargazers_count": 120,
                   "description": "An agent", "language": "Python"}]})
    assert gh[0]["title"] == "a/b（★120）" and "Python" in gh[0]["text"]
    assert "created:>2026-12-30" in calls[0]["q"]


def test_rss_filtered_by_keywords():
    rss = """<rss><channel>
    <item><title>LLMの新しい論文</title><link>https://n.example/1</link><description>詳細</description></item>
    <item><title>天気の話</title><link>https://n.example/2</link><description>晴れ</description></item>
    </channel></rss>"""
    items = sources.feed("https://n.example/rss", ["llm"], get=lambda url, params=None, accept_json=True: rss)
    assert [i["url"] for i in items] == ["https://n.example/1"]


# ── ニュースのダイジェスト ───────────────────────

def _item(n):
    return {"id": f"hn:{n}", "source": "Hacker News", "title": f"記事{n}", "url": f"https://x/{n}", "text": "本文"}


def test_collect_dedupes_and_skips_delivered():
    news.ensure()
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('LLM')")
    fetchers = {"a": lambda k: [_item(1), _item(2)], "b": lambda k: [_item(2), _item(3)]}

    fresh, errors = news.collect(fetchers)
    assert [i["id"] for _, i in fresh] == ["hn:1", "hn:2", "hn:3"]

    news.record(_item(1), "要約")
    fresh, _ = news.collect(fetchers)
    assert [i["id"] for _, i in fresh] == ["hn:2", "hn:3"]


def test_collect_reports_source_errors():
    news.ensure()
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('LLM')")

    def broken(keyword):
        raise sources.SourceError("api.github.com から取得できませんでした（ConnectError）")

    fresh, errors = news.collect({"ok": lambda k: [_item(1)], "bad": broken})
    assert len(fresh) == 1 and "github" in errors[0]


def test_digest_sends_summaries_with_save_buttons(fake_llm, monkeypatch):
    news.ensure()
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('LLM')")
    monkeypatch.setattr(news, "collect", lambda: ([("LLM", _item(7))], []))
    sent = []

    async def send(text, markup):
        sent.append((text, markup))

    assert asyncio.run(news.digest(send)) == 1
    assert "新着 1件" in sent[0][0]
    body, markup = sent[1]
    assert "記事7" in body and "・一つ目" in body and "https://x/7" in body
    payload = markup.inline_keyboard[0][0].callback_data

    query = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(news.on_callback(query, payload.split(":", 2)[2]))
    assert "保存しました" in query.message.reply_text.call_args.args[0]
    assert notes.search("記事7")


def test_digest_without_topics_asks_to_register():
    sent = []

    async def send(text, markup):
        sent.append(text)

    asyncio.run(news.digest(send))
    assert "/topic add" in sent[0]


def test_topic_and_feed_commands():
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=message)
    asyncio.run(news.cmd_topic(update, SimpleNamespace(args=["add", "ローカルLLM"])))
    asyncio.run(news.cmd_topic(update, SimpleNamespace(args=[])))
    assert "1. ローカルLLM" in message.reply_text.call_args.args[0]
    asyncio.run(news.cmd_topic(update, SimpleNamespace(args=["del", "1"])))
    assert news.topics() == []

    asyncio.run(news.cmd_feed(update, SimpleNamespace(args=["add", "javascript:alert(1)"])))
    assert "使えません" in message.reply_text.call_args.args[0]
    asyncio.run(news.cmd_feed(update, SimpleNamespace(args=["add", "https://n.example/rss"])))
    assert news.feeds()[0]["url"] == "https://n.example/rss"


def test_news_message_runs_digest(monkeypatch):
    called = []

    async def fake_digest(send):
        called.append(1)
        await send("📰 新しい記事はありませんでした。", None)
        return 0

    monkeypatch.setattr(news, "digest", fake_digest)
    handled, replies, _ = _say("ニュース")
    assert handled and called and "新しい記事" in replies[-1]
