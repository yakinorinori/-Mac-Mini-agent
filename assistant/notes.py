"""要約メモの保存と検索。Markdownファイル（~/agent/notes/年/月/）と assistant.db の索引。

要約はローカルLLMで行う。LLMが使えない時は、本文の先頭の文で代わりにする。
"""
import json
import re
import time
from datetime import datetime
from pathlib import Path

from assistant import llm
from assistant.runtime import RT

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    url TEXT,
    tags TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    path TEXT NOT NULL,
    created REAL NOT NULL
);
"""
MAX_TAGS = 5


def notes_dir() -> Path:
    value = RT.db.get("notes_dir")
    return Path(value).expanduser() if value else Path.home() / "agent" / "notes"


def ensure_schema():
    RT.db.ensure(SCHEMA)


def summarize(text: str, title_hint: str = "") -> dict:
    """{"title", "summary": [3行], "tags": [...]} を返す。"""

    prompt = (
        "次の文章を読み、日本語で要点を3行にまとめ、内容を表すタグを3〜5個付けてください。"
        '形式: {"title": "短いタイトル", "summary": ["1行目", "2行目", "3行目"], "tags": ["タグ", ...]}\n'
        f"元のタイトル: {title_hint}\n\n本文:\n{text[:8000]}"
    )
    try:
        data = llm.ask_json(prompt)
        summary = [str(s).strip() for s in data.get("summary", []) if str(s).strip()][:3]
        tags = [re.sub(r"[#\s,]", "", str(t))[:20] for t in data.get("tags", [])]
        tags = [t for t in tags if t][:MAX_TAGS]
        title = str(data.get("title") or title_hint or summary[0] if summary else title_hint).strip()[:100]
        if summary:
            return {"title": title or "メモ", "summary": summary, "tags": tags}
    except (llm.LLMError, AttributeError, TypeError):
        pass

    sentences = [s.strip() for s in re.split(r"(?<=[。.!?！？])\s*", text) if len(s.strip()) >= 5]
    return {"title": (title_hint or (sentences[0] if sentences else "メモ"))[:100],
            "summary": sentences[:3] or [text[:100]], "tags": []}


def _slug(title: str) -> str:
    slug = re.sub(r"[^\w\-]+", "-", title, flags=re.UNICODE).strip("-")[:40]
    return slug or "note"


def save(result: dict, body: str, url: str | None = None, now: datetime | None = None) -> dict:
    """Markdownに保存し、索引に加える。保存したノート（id, path）を返す。"""

    ensure_schema()
    now = now or RT.now()
    directory = notes_dir() / f"{now:%Y}" / f"{now:%m}"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{now:%Y-%m-%d-%H%M%S}-{_slug(result['title'])}.md"

    front = {"title": result["title"], "date": now.isoformat(timespec="seconds"), "tags": result["tags"]}
    if url:
        front["url"] = url
    lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in front.items()] + ["---", ""]
    lines.append(f"# {result['title']}\n")
    if url:
        lines.append(f"元: {url}\n")
    lines.append("## 要点")
    lines += [f"- {s}" for s in result["summary"]]
    if result["tags"]:
        lines.append("\n" + " ".join(f"#{t}" for t in result["tags"]))
    lines.append("\n## 本文\n")
    lines.append(body[:20000])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cursor = RT.db.execute(
        "INSERT INTO notes (title, url, tags, summary, path, created) VALUES (?, ?, ?, ?, ?, ?)",
        (result["title"], url, ",".join(result["tags"]), "\n".join(result["summary"]), str(path), time.time()),
    )
    return {"id": cursor.lastrowid, "path": path}


def search(query: str, limit=5) -> list[dict]:
    """タイトル、タグ、要約にキーワードを含むノート（新しい順）。スペース区切りはすべてを含むもの。"""

    ensure_schema()
    words = [w for w in re.split(r"[\s　]+", query.strip()) if w][:5]
    if not words:
        return []
    where = " AND ".join("(title LIKE ? OR tags LIKE ? OR summary LIKE ?)" for _ in words)
    params = [p for w in words for p in (f"%{w}%",) * 3]
    return RT.db.rows(f"SELECT * FROM notes WHERE {where} ORDER BY created DESC LIMIT ?", (*params, limit))


def format_result(result: dict, url: str | None = None) -> str:
    lines = [f"📌 {result['title']}"]
    lines += [f"・{s}" for s in result["summary"]]
    if result["tags"]:
        lines.append(" ".join(f"#{t}" for t in result["tags"]))
    if url:
        lines.append(url)
    return "\n".join(lines)
