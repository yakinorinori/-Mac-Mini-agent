"""音声でボタンを選ぶ（「1つ目で」「取り消して」「はい」「やめて」）。

- アシスタントが最後に出したボタンを覚えておき、音声メモ・Alexaの依頼でそのボタンを押したのと同じ処理をする
- 音声で選べるのは、各機能が voice_actions に挙げた操作（タスクや支出の取り消し、チェックリスト、返信案の調整など
  Mac内の記録だけを変えるもの）。カレンダー登録・メール送信など承認が必要な操作はボタンだけで、音声では押さない
- 覚えておくのは10分間。新しい依頼を受けたら忘れる（前の依頼のボタンを取り違えないため）
- AI秘書や承認ボタン（main.py が出すもの）は覚えないので、その直後の「はい」は「ボタンで選んでください」と返す
"""
import json
import os
import re
import time

from assistant.features import FEATURES
from assistant.runtime import RT

KEY = "voice_choices"
TTL_SECONDS = 10 * 60
MAX_SPOKEN = 20

_KANJI = {c: i + 1 for i, c in enumerate("一二三四五六七八九")}
_ORDINAL = re.compile(
    r"^(?:(?P<n>[1-9])|(?P<k>[一二三四五六七八九]))\s*(?:つ目|つめ|番目|個目|こめ)(?:の(?:候補|やつ|ボタン|方)?)?"
    r"(?:で|に(?:して)?|を(?:選ぶ|選んで|押して)?|が(?:いい)?)?$"
)
_EDGE = re.compile(r"^(?P<which>最初|一番上|最後|一番下)(?:の(?:候補|やつ|ボタン|方)?)?(?:で|に(?:して)?|を(?:選んで|押して)?)?$")
_YES = re.compile(r"^(?:はい|うん|ええ|オッケー|OK|ok|オーケー|いいよ|いいです|それで(?:いい|お願い)?|決定|お願いします|お願い)"
                  r"(?:\s*(?:それで|いいよ|大丈夫|決定))*$")
_NO = re.compile(r"^(?:いいえ|いや|やめて|やめる|やめとく|キャンセル|なし|いらない|結構です|だめ)$")
_SUFFIX = re.compile(r"(?:を押して|ボタン|して|で|に)$")
_LEADING_SYMBOLS = re.compile(r"^[^\w]+", re.UNICODE)


# ── 覚える ───────────────────────────────────

def _feature_and_action(data):
    parts = data.split(":", 3)
    if len(parts) < 3 or parts[0] != "as":
        return None, None
    feature = next((f for f in FEATURES if f.name == parts[1]), None)
    return feature, parts[2]


def _safe(data) -> bool:
    feature, action = _feature_and_action(data)
    return feature is not None and action in feature.voice_actions


def remember(markup):
    """ボタン付きの返信を出した時に呼ぶ。アシスタントのボタンがあれば覚え直す。"""

    if markup is None or RT.db is None:
        return
    options = []
    for row in getattr(markup, "inline_keyboard", ()):
        for button in row:
            data = getattr(button, "callback_data", None)
            if isinstance(data, str) and data.startswith("as:"):
                options.append({"label": button.text, "data": data, "safe": _safe(data)})
    if options:
        RT.db.set(KEY, json.dumps({"at": time.time(), "options": options}, ensure_ascii=False))


def forget():
    if RT.db is not None:
        RT.db.delete(KEY)


def current():
    raw = RT.db.get(KEY) if RT.db is not None else None
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return []
    if not data or time.time() - data.get("at", 0) > TTL_SECONDS:
        return []
    return data.get("options", [])


# ── 選ぶ ────────────────────────────────────

def _core(label: str) -> str:
    return _LEADING_SYMBOLS.sub("", label).strip()


def is_choice_phrase(text: str) -> bool:
    s = text.strip()
    return bool(_ORDINAL.match(s) or _EDGE.match(s) or _YES.match(s) or _NO.match(s))


def pick(text: str, options):
    """話した言葉に合うボタンを1つ返す。なければ None（合うものが2つ以上でも None）。"""

    s = text.strip()
    if not options or not s or len(s) > MAX_SPOKEN:
        return None

    ordinal = _ORDINAL.match(s)
    if ordinal:
        index = int(ordinal.group("n")) if ordinal.group("n") else _KANJI[ordinal.group("k")]
        return options[index - 1] if index <= len(options) else None

    edge = _EDGE.match(s)
    if edge:
        return options[0] if edge.group("which") in ("最初", "一番上") else options[-1]

    if _YES.match(s):
        # 「✅」で始まるボタンが1つだけなら、それを押す（チェックリストの項目は除く）
        hits = [o for o in options if o["label"].startswith("✅") and ":chk:" not in o["data"]]
        return hits[0] if len(hits) == 1 else None

    if _NO.match(s):
        hits = [o for o in options if o["label"].startswith("🚫") or "やめ" in o["label"] or "キャンセル" in o["label"]]
        return hits[0] if len(hits) == 1 else None

    # ボタンの文字で選ぶ（「取り消して」→「↩️ 取り消す」、「短くして」→「✂️ 短く」、「充電器」→チェックリストの項目）
    spoken = _SUFFIX.sub("", s) or s
    if len(spoken) < 2:
        return None
    hits = []
    for option in options:
        core = _core(option["label"])
        if not core:
            continue
        prefix = len(os.path.commonprefix([spoken, core]))
        # ボタンの文字の一部（「丁寧」→「もっと丁寧に」）か、活用の違いだけ（「取り消」→「取り消す」）
        if spoken in core or (prefix >= 2 and prefix >= len(spoken) - 1 and prefix >= len(core) - 1):
            hits.append(option)
    return hits[0] if len(hits) == 1 else None
