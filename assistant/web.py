"""Webページの取得と本文の取り出し（標準ライブラリとhttpxだけ）。

自宅のネットワークやMac自身（192.168.x.x、localhost など）には取りに行かない。
"""
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

TIMEOUT_SECONDS = 15
MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 20000
USER_AGENT = "Mozilla/5.0 (Macintosh) personal-assistant"
URL = re.compile(r"https?://[^\s<>「」『』（）()]+")


class FetchError(Exception):
    pass


def is_public_url(url: str, resolve=socket.getaddrinfo) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = resolve(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except (socket.gaierror, UnicodeError, ValueError):
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved \
                or address.is_multicast or address.is_unspecified:
            return False
    return bool(infos)


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg", "iframe"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.title, self._skip, self._in_title = [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def extract(html: str):
    """(タイトル, 本文) を返す。"""

    parser = _TextExtractor()
    parser.feed(html)
    text = re.sub(r"[ \t\u3000]+", " ", "".join(parser.parts))
    lines = [line.strip() for line in text.splitlines()]
    # 短すぎる行（メニューの残りなど）は落とす
    body = "\n".join(line for line in lines if len(line) >= 20 or (line and line[-1] in "。.!?！？"))
    return parser.title.strip()[:200], body[:MAX_TEXT_CHARS]


def fetch(url: str, client_get=None, resolve=socket.getaddrinfo):
    """(タイトル, 本文, 最終URL) を返す。"""

    if not is_public_url(url, resolve):
        raise FetchError("このURLは取得できません（自宅のネットワーク内や不正なURL）")

    get = client_get or (lambda u: httpx.get(u, timeout=TIMEOUT_SECONDS, follow_redirects=True,
                                             headers={"User-Agent": USER_AGENT}))
    try:
        response = get(url)
        response.raise_for_status()
    except httpx.HTTPError as e:
        raise FetchError(f"ページを取得できませんでした（{type(e).__name__}）") from None

    final = str(getattr(response, "url", url))
    if final != url and not is_public_url(final, resolve):
        raise FetchError("転送先のURLは取得できません")

    kind = response.headers.get("content-type", "")
    if "html" not in kind and "text" not in kind:
        raise FetchError(f"文章のページではありません（{kind.split(';')[0] or '不明'}）")
    if len(response.content) > MAX_BYTES:
        raise FetchError("ページが大きすぎます")

    if "html" in kind:
        title, body = extract(response.text)
    else:
        title, body = "", response.text[:MAX_TEXT_CHARS]

    if len(body) < 50:
        raise FetchError("本文を読み取れませんでした（ログインが必要なページや、画像だけのページかもしれません）")
    return title, body, final
