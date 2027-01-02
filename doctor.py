"""導入チェック（/doctor）。本番のMacで、機能に必要なものがそろっているかを一度に確かめる。

確かめるもの:
- agent-helper（AI秘書、タスクの時間確保、レシートの読み取り）とカレンダーの許可
- ローカルLLM（Ollama）と使うモデル
- 音声メモの文字起こし（whisper.cpp、ffmpeg、モデル）と読み上げ（say）
- 設定の漏れ（/home、/brief、/weather、/calendar など）
足りないものには、直し方（コマンドや設定）を添える。
トークン、.env、依頼文は読まない・表示しない。外部のサービスへは何も送らない（Ollama は Mac 内）。
"""
import stat
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

OK, WARN, NG = "ok", "warn", "ng"
MARK = {OK: "✅", WARN: "⚠️", NG: "❌"}
HELPER_BUILD = "cd ~/TelegramBot && mkdir -p ~/agent/bin && swiftc -O macos/agent_helper.swift -o ~/agent/bin/agent-helper"


@dataclass
class Check:
    group: str
    name: str
    status: str
    detail: str = ""
    fix: str = ""


# ── 個別の確認（依存は引数で受け取り、テストで差し替える） ─────────────

def check_helper(helper, tz) -> list[Check]:
    if not helper.available():
        return [Check("AI秘書", "agent-helper", NG, f"見つかりません（{helper.helper_path()}）", HELPER_BUILD)]

    checks = [Check("AI秘書", "agent-helper", OK, str(helper.helper_path()))]
    start = datetime.combine(datetime.now(tz).date(), time(0), tzinfo=tz)
    try:
        events = helper.events(start, start + timedelta(days=1))
        checks.append(Check("AI秘書", "カレンダーの読み取り", OK, f"今日の予定 {len(events)}件"))
    except Exception as e:
        checks.append(Check("AI秘書", "カレンダーの読み取り", NG, str(e)[:120],
                            "Mac miniのターミナルで ~/agent/bin/agent-helper events --from 今日 --to 明日 を1回実行し、"
                            "許可ダイアログで「許可」。システム設定 > プライバシーとセキュリティ > カレンダー も確認"))
    return checks


def check_ollama(planner, models: dict) -> list[Check]:
    wanted = sorted({m for m in models.values() if m})
    if planner is None:
        return [Check("ローカルLLM", "Ollama", NG, "使えません", "brew install ollama、ollama serve")]
    try:
        listed = planner.ollama_client.models.list()
        installed = {getattr(m, "id", "") for m in getattr(listed, "data", listed)}
    except Exception as e:
        return [Check("ローカルLLM", "Ollama", NG, f"つながりません（{type(e).__name__}）",
                      "Ollama を起動（アプリを開く、または ollama serve）")]

    checks = [Check("ローカルLLM", "Ollama", OK, f"{len(installed)}個のモデル")]
    for model in wanted:
        present = model in installed or f"{model}:latest" in installed
        checks.append(Check("ローカルLLM", model, OK if present else NG,
                            "" if present else "未導入", "" if present else f"ollama pull {model}"))
    return checks


def check_voice(voice, speech) -> list[Check]:
    checks = []
    problems = voice.setup_problems()
    checks.append(Check("音声", "文字起こし（音声メモ）", NG if problems else OK,
                        "足りないもの: " + "、".join(problems) if problems else "",
                        "python -m voice --check で確認（モデルの取得方法もロードマップ参照）" if problems else ""))
    problems = speech.setup_problems()
    checks.append(Check("音声", "読み上げ（返答の音声）", WARN if problems else OK,
                        "足りないもの: " + "、".join(problems) if problems else "",
                        "python -m speech --check で確認" if problems else ""))
    return checks


def check_settings(store, assistant_db) -> list[Check]:
    def setting(key):
        return store.get_setting(key)

    def kv(key, default=None):
        return assistant_db.get(key, default) if assistant_db is not None else default

    checks = [
        Check("設定", "出発地（/home）", OK if setting("home_address") else WARN,
              "設定済み（住所は表示しません）" if setting("home_address") else "未設定（電車と車の経路を出せません）",
              "" if setting("home_address") else "/home 自宅の住所"),
        Check("設定", "朝の予定（/brief）", OK if setting("brief_time") else WARN,
              setting("brief_time") or "未設定（朝の通知なし）", "" if setting("brief_time") else "/brief 07:00"),
        Check("設定", "登録先のカレンダー（/calendar）", OK,
              setting("secretary_calendar") or "既定のカレンダー（変えるなら /calendar 名前）"),
    ]

    if assistant_db is None:
        checks.append(Check("設定", "アシスタントのデータ", NG, "開けません", "本番Botを再起動（/restart prod）"))
        return checks

    weather = kv("weather_location")
    checks.append(Check("設定", "天気（/weather）", OK if weather else WARN,
                        weather.split("|")[0] if weather else "未設定", "" if weather else "/weather 地名"))
    checks.append(Check("設定", "未読メールの要約（/mailbrief）", OK,
                        "オン（Mailの操作の許可が必要）" if kv("mail_brief") == "on" else "オフ（使うなら /mailbrief on）"))
    try:
        topics = assistant_db.rows("SELECT COUNT(*) AS n FROM topics")[0]["n"]
    except Exception:
        topics = 0
    checks.append(Check("設定", "ニュースのキーワード（/topic）", OK if topics else WARN,
                        f"{topics}件" if topics else "未登録", "" if topics else "/topic add キーワード"))
    checks.append(Check("設定", "音声の言い換え（/understand）", OK,
                        "オフ" if kv("understand") == "off" else "オン"))

    path = Path(getattr(assistant_db, "path", ""))
    if path.is_file():
        mode = stat.S_IMODE(path.stat().st_mode)
        checks.append(Check("設定", "データの権限", OK if mode == 0o600 else NG, f"{mode:o}",
                            "" if mode == 0o600 else f"chmod 600 {path}"))
    return checks


# ── まとめ ───────────────────────────────────

def format_report(checks: list[Check]) -> str:
    counts = {s: sum(c.status == s for c in checks) for s in (OK, WARN, NG)}
    lines = [f"🩺 導入チェック（✅{counts[OK]} ⚠️{counts[WARN]} ❌{counts[NG]}）"]
    group = None
    for check in checks:
        if check.group != group:
            group = check.group
            lines.append(f"\n【{group}】")
        line = f"{MARK[check.status]} {check.name}"
        if check.detail:
            line += f": {check.detail}"
        lines.append(line)
        if check.fix and check.status != OK:
            lines.append(f"　→ {check.fix}")
    if counts[NG] == 0 and counts[WARN] == 0:
        lines.append("\nすべてそろっています。")
    elif counts[NG] == 0:
        lines.append("\n必要なものはそろっています（⚠️ は使う機能だけ設定してください）。")
    return "\n".join(lines)


def run(helper, planner, models, voice, speech, store, assistant_db, tz) -> str:
    checks = []
    for step in (lambda: check_helper(helper, tz), lambda: check_ollama(planner, models),
                 lambda: check_voice(voice, speech), lambda: check_settings(store, assistant_db)):
        try:
            checks += step()
        except Exception as e:
            checks.append(Check("その他", "確認中のエラー", NG, type(e).__name__))
    return format_report(checks)

