"""導入チェック（/doctor）のテスト。agent-helper、Ollama、音声はモックする。"""
import asyncio
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import doctor
from assistant.runtime import RT

JST = timezone(timedelta(hours=9))
MODELS = {"easy": "qwen2.5:3b", "medium": "qwen2.5:7b", "hard": "deepseek-r1:7b", "api": None}


class Helper:
    def __init__(self, available=True, events=None, error=None):
        self._available, self._events, self._error = available, events or [], error

    def available(self):
        return self._available

    def helper_path(self):
        return Path("/Users/me/agent/bin/agent-helper")

    def events(self, start, end):
        if self._error:
            raise self._error
        return self._events


def planner(models=("qwen2.5:3b", "qwen2.5:7b", "deepseek-r1:7b"), error=None):
    listing = MagicMock(side_effect=error) if error else MagicMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(id=m) for m in models]))
    return SimpleNamespace(ollama_client=SimpleNamespace(models=SimpleNamespace(list=listing)))


def module(problems=()):
    return SimpleNamespace(setup_problems=lambda: list(problems))


class Store:
    def __init__(self, **values):
        self.values = values

    def get_setting(self, key):
        return self.values.get(key)


def _statuses(checks):
    return {c.name: c.status for c in checks}


def test_all_good():
    RT.db.set("weather_location", "世田谷区|35.6|139.6")
    RT.db.ensure("CREATE TABLE IF NOT EXISTS topics (id INTEGER PRIMARY KEY, keyword TEXT)")
    RT.db.execute("INSERT INTO topics (keyword) VALUES ('LLM')")
    report = doctor.run(Helper(events=[{}, {}]), planner(), MODELS, module(), module(),
                        Store(home_address="東京都", brief_time="07:00"), RT.db, JST)
    assert report.startswith("🩺 導入チェック（") and "❌0" in report and "⚠️0" in report
    assert "すべてそろっています" in report
    assert "今日の予定 2件" in report
    assert "東京都" not in report  # 住所は表示しない


def test_missing_helper_shows_build_command():
    checks = doctor.check_helper(Helper(available=False), JST)
    assert checks[0].status == doctor.NG and "swiftc" in checks[0].fix


def test_calendar_permission_error():
    checks = doctor.check_helper(Helper(error=RuntimeError("カレンダーへのアクセスが許可されていません")), JST)
    assert _statuses(checks) == {"agent-helper": doctor.OK, "カレンダーの読み取り": doctor.NG}
    assert "許可" in checks[1].fix


def test_missing_model_shows_pull_command():
    checks = doctor.check_ollama(planner(models=("qwen2.5:7b",)), MODELS)
    fixes = {c.name: c.fix for c in checks}
    assert fixes["qwen2.5:3b"] == "ollama pull qwen2.5:3b" and fixes["deepseek-r1:7b"] == "ollama pull deepseek-r1:7b"
    assert _statuses(checks)["qwen2.5:7b"] == doctor.OK


def test_latest_tag_counts_as_installed():
    checks = doctor.check_ollama(planner(models=("qwen2.5:3b:latest", "qwen2.5:7b", "deepseek-r1:7b")), MODELS)
    assert all(c.status == doctor.OK for c in checks)


def test_ollama_not_running():
    checks = doctor.check_ollama(planner(error=ConnectionError()), MODELS)
    assert checks[0].status == doctor.NG and "Ollama" in checks[0].fix
    assert doctor.check_ollama(None, MODELS)[0].status == doctor.NG


def test_voice_problems():
    checks = doctor.check_voice(module(["whisper-cli（brew install whisper-cpp）"]), module(["say（macOSのみ）"]))
    assert [c.status for c in checks] == [doctor.NG, doctor.WARN]
    assert "whisper-cli" in checks[0].detail


def test_settings_warnings_and_fixes():
    checks = doctor.check_settings(Store(), RT.db)
    fixes = {c.name: c.fix for c in checks}
    assert fixes["出発地（/home）"] == "/home 自宅の住所"
    assert fixes["朝の予定（/brief）"] == "/brief 07:00"
    assert fixes["天気（/weather）"] == "/weather 地名"
    assert fixes["ニュースのキーワード（/topic）"] == "/topic add キーワード"
    assert _statuses(checks)["データの権限"] == doctor.OK


def test_settings_without_assistant_db():
    checks = doctor.check_settings(Store(home_address="x"), None)
    assert checks[-1].status == doctor.NG


def test_report_continues_after_a_broken_check(monkeypatch):
    monkeypatch.setattr(doctor, "check_helper", MagicMock(side_effect=RuntimeError()))
    report = doctor.run(Helper(), planner(), MODELS, module(), module(), Store(), RT.db, JST)
    assert "確認中のエラー" in report and "ローカルLLM" in report


def test_report_mentions_only_fixes_for_problems():
    report = doctor.format_report([doctor.Check("A", "x", doctor.OK, "", "直し方"),
                                   doctor.Check("A", "y", doctor.WARN, "未設定", "/y")])
    assert "直し方" not in report and "→ /y" in report
    assert "必要なものはそろっています" in report


def test_doctor_command_registered(monkeypatch):
    import main
    from telegram.ext import CommandHandler
    monkeypatch.setattr(main, "TOKEN", "123:abc")
    app = main.build_application()
    commands = {c for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert "doctor" in commands


def test_doctor_command_replies(monkeypatch):
    import main
    monkeypatch.setattr(main.doctor, "run", lambda *args: "🩺 導入チェック（✅1 ⚠️0 ❌0）")
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(main.run_doctor(update, None))
    assert update.message.reply_text.call_args.args[0].startswith("🩺 導入チェック")
