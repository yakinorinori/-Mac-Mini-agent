"""AI秘書の予定の読み取り（曜日、「〜頃」、朝・夜、正午など）と、読めない音声の予定の言い換えのテスト。"""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import assistant
from assistant import llm
from assistant.runtime import RT
from secretary import core as sec

NOW = datetime(2027, 1, 2, 9, 0)  # 土曜


@pytest.mark.parametrize("text, expected", [
    ("来週の火曜の2時頃に渋谷で打ち合わせ", ("打ち合わせ", date(2027, 1, 5), time(14), None, "渋谷", sec.OUTING)),
    ("金曜の夜7時に新宿で飲み会", ("飲み会", date(2027, 1, 8), time(19), None, "新宿", sec.OUTING)),
    ("月曜10時に会議", ("会議", date(2027, 1, 4), time(10), None, None, sec.EVENT)),
    ("3日後の朝9時に病院に行く", ("病院", date(2027, 1, 5), time(9), None, "病院", sec.OUTING)),
    ("1/10 14:00に品川で面談", ("面談", date(2027, 1, 10), time(14), None, "品川", sec.OUTING)),
    ("明日の正午に恵比寿でランチ", ("ランチ", date(2027, 1, 3), time(12), None, "恵比寿", sec.OUTING)),
    ("明日2時から4時まで会議", ("会議", date(2027, 1, 3), time(14), time(16), None, sec.EVENT)),
    ("再来週の月曜午前11時に面接", ("面接", date(2027, 1, 11), time(11), None, None, sec.EVENT)),
    ("明日夕方5時に歯医者に行く", ("歯医者", date(2027, 1, 3), time(17), None, "歯医者", sec.OUTING)),
    ("明日の午後3時くらいに打ち合わせ", ("打ち合わせ", date(2027, 1, 3), time(15), None, None, sec.EVENT)),
    ("今週の土曜の夜8時に予定を入れて 食事", ("食事", date(2027, 1, 2), time(20), None, None, sec.EVENT)),
    ("来週水曜中に請求書を送る", ("請求書を送る", date(2027, 1, 6), None, None, None, sec.TASK)),
])
def test_spoken_appointments(text, expected):
    a = sec.parse_appointment(text, NOW)
    assert (a.title, a.day, a.start, a.end, a.location, a.kind) == expected


def test_same_weekday_means_today():
    a = sec.parse_appointment("土曜の夜7時に新宿で食事", NOW)
    assert a.day == date(2027, 1, 2)


def test_implicit_afternoon_is_explained():
    a = sec.parse_appointment("月曜2時に会議", NOW)
    assert a.start == time(14) and "午後2時" in a.note
    text = sec.proposal_text(a, [], {})
    assert "ℹ️" in text and "午前2時" in text
    # 午前・午後を言った時や7時以降は補わない
    assert sec.parse_appointment("月曜午前2時に会議", NOW).note == ""
    assert sec.parse_appointment("月曜8時に会議", NOW).start == time(8)


def test_note_survives_round_trip():
    a = sec.parse_appointment("月曜2時に会議", NOW)
    assert sec.Appointment.from_dict(a.to_dict()).note == a.note
    old = a.to_dict()
    del old["note"]  # 以前に保存した提案（note なし）も読める
    assert sec.Appointment.from_dict(old).note == ""


@pytest.mark.parametrize("text", ["月曜25時に会議", "月曜24時に会議", "月曜10時70分に会議"])
def test_impossible_times(text):
    assert sec.parse_appointment(text, NOW) is None


def test_past_weekday_time_is_rejected():
    with pytest.raises(ValueError):
        sec.parse_appointment("土曜の朝8時に会議", NOW)


# ── 読めない音声の予定を言い換えてAI秘書へ ───────────────────

@pytest.fixture
def rewriting(monkeypatch):
    state = {"text": None}
    monkeypatch.setattr(RT, "clock", lambda: datetime(2027, 1, 2, 9, 0, tzinfo=timezone(timedelta(hours=9))))
    monkeypatch.setattr(RT, "planner", object())
    monkeypatch.setattr(llm, "ask_json", lambda prompt, model=None: {"text": state["text"]})
    return state


def test_understand_passes_appointment_to_secretary(rewriting):
    rewriting["text"] = "来週の火曜 2時に渋谷で打ち合わせ"
    seen = []

    async def secretary(message, text):
        seen.append(text)
        await message.reply_text("提案")
        return True

    message = SimpleNamespace(reply_text=AsyncMock())
    handled = asyncio.run(assistant.understand(message, "来週火曜あたり2時ごろ渋谷で打ち合わせ入ってる", secretary=secretary))
    assert handled and seen == ["来週の火曜 2時に渋谷で打ち合わせ"]
    assert message.reply_text.call_args.args[0].startswith("🧠 「来週の火曜 2時に渋谷で打ち合わせ」と受け取りました。")


def test_understand_rejects_invented_time_for_appointment(rewriting):
    rewriting["text"] = "来週の火曜 15時に渋谷で打ち合わせ"
    secretary = AsyncMock(return_value=True)
    handled = asyncio.run(assistant.understand(SimpleNamespace(reply_text=AsyncMock()),
                                               "来週火曜あたり渋谷で打ち合わせ入ってる", secretary=secretary))
    assert handled is False and secretary.await_count == 0


def test_main_voice_appointment_goes_to_secretary_proposal(rewriting, monkeypatch):
    import main
    rewriting["text"] = "1月10日 14時に品川で面談"
    monkeypatch.setattr(main.app_context, "dev_mode", False)
    monkeypatch.setattr(main.agent, "plan", MagicMock(side_effect=AssertionError("LLMの計画へ回さない")))
    monkeypatch.setattr(main.sec_helper, "available", lambda: True)
    proposals = []

    async def propose(message, appointment):
        proposals.append(appointment)

    monkeypatch.setattr(main, "propose_appointment", propose)
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()), effective_user=SimpleNamespace(id=111))
    asyncio.run(main.handle_text(update, "えっと十日の14時に品川で面談あったはず", from_voice=True))
    assert proposals and proposals[0].title == "面談" and proposals[0].start == time(14)
