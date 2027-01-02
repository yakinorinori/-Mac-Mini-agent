"""ニュースと論文の取得元（arXiv、Hacker News、GitHub、RSS/Atom）。APIキー不要のものだけ。

送るのは登録したキーワードだけ。各関数は [{"id", "source", "title", "url", "text"}] を返す。
"""
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta

import httpx

TIMEOUT_SECONDS = 15
USER_AGENT = "personal-assistant/1.0"
ATOM = "{http://www.w3.org/2005/Atom}"


class SourceError(Exception):
    pass


def _get(url, params=None, accept_json=True):
    try:
        response = httpx.get(url, params=params, timeout=TIMEOUT_SECONDS, follow_redirects=True,
                             headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
        return response.json() if accept_json else response.text
    except (httpx.HTTPError, ValueError) as e:
        raise SourceError(f"{url.split('/')[2]} から取得できませんでした（{type(e).__name__}）") from None


def _clean(text: str, limit=1500) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()[:limit]


def _text(entry, tag):
    """子の要素（<b> など）を含んでいても文字をすべて取り出す。"""
    node = entry.find(tag)
    return "".join(node.itertext()) if node is not None else ""


def arxiv(keyword, limit=5, get=None):
    text = (get or _get)("https://export.arxiv.org/api/query", {
        "search_query": f'all:"{keyword}"', "sortBy": "submittedDate", "sortOrder": "descending",
        "max_results": limit}, accept_json=False)
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise SourceError("arXivの結果を読めませんでした") from None
    items = []
    for entry in root.findall(f"{ATOM}entry"):
        url = (entry.findtext(f"{ATOM}id") or "").strip()
        items.append({"id": f"arxiv:{url.rsplit('/', 1)[-1]}", "source": "arXiv",
                      "title": _clean(_text(entry, f"{ATOM}title"), 300), "url": url,
                      "text": _clean(_text(entry, f"{ATOM}summary"))})
    return items


def hackernews(keyword, limit=5, min_points=20, get=None):
    data = (get or _get)("https://hn.algolia.com/api/v1/search_by_date", {
        "query": keyword, "tags": "story", "numericFilters": f"points>{min_points}", "hitsPerPage": limit})
    return [{"id": f"hn:{hit['objectID']}", "source": "Hacker News", "title": _clean(hit.get("title"), 300),
             "url": hit.get("url") or f"https://news.ycombinator.com/item?id={hit['objectID']}",
             "text": _clean(hit.get("story_text") or hit.get("title"))}
            for hit in data.get("hits", []) if hit.get("title")]


def github(keyword, limit=5, days=7, today=None, get=None):
    since = ((today or date.today()) - timedelta(days=days)).isoformat()
    data = (get or _get)("https://api.github.com/search/repositories", {
        "q": f"{keyword} created:>{since}", "sort": "stars", "order": "desc", "per_page": limit})
    return [{"id": f"gh:{repo['full_name']}", "source": "GitHub",
             "title": f"{repo['full_name']}（★{repo.get('stargazers_count', 0)}）", "url": repo["html_url"],
             "text": _clean(repo.get("description") or "") + (f" 言語: {repo['language']}" if repo.get("language") else "")}
            for repo in data.get("items", [])]


def feed(url, keywords=(), limit=10, get=None):
    """RSSまたはAtomの項目。keywords があれば、タイトルか本文に含むものだけ。"""

    text = (get or _get)(url, accept_json=False)
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise SourceError("フィードを読めませんでした") from None

    entries = root.findall(".//item") or root.findall(f".//{ATOM}entry")
    items = []
    for entry in entries:
        title = entry.findtext("title") or entry.findtext(f"{ATOM}title") or ""
        link = entry.findtext("link") or ""
        if not link:
            node = entry.find(f"{ATOM}link")
            link = node.get("href", "") if node is not None else ""
        body = entry.findtext("description") or entry.findtext(f"{ATOM}summary") or entry.findtext(f"{ATOM}content") or ""
        haystack = f"{title} {body}".lower()
        if keywords and not any(k.lower() in haystack for k in keywords):
            continue
        items.append({"id": f"rss:{link or title}"[:300], "source": url.split("/")[2], "title": _clean(title, 300),
                      "url": link.strip(), "text": _clean(body)})
        if len(items) >= limit:
            break
    return items
