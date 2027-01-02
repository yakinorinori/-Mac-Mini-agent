"""AI秘書の中身。依頼文の読み取り、用事の種類の判別、移動の提案、1日の予定の文章づくり。

LLMは使わない（決まった形で確実に読めるものだけを扱い、速く返す）。macOSの操作は helper.py。

用事の種類:
- OUTING（どこかへ行く用事）: 行き先がある。電車と車の2通りの経路と、家を出る時刻、アラームを提案する
- TASK（その日のうちにやる用事）: 時刻がない、または「今日中に」「やる」など。終日の予定として入れ、朝に通知する
- EVENT（時刻の決まった用事、移動なし）: 時刻はあるが行き先がない。時刻どおりに入れる
"""
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable, Optional
from urllib.parse import quote

from agent.calendar_rules import _DATE, _TIME, _resolve_date, _resolve_time

# 予定の読み取りで使う日付と時刻（calendar_rules の形に、話し言葉の言い方を足したもの）
# 曜日（来週の火曜、金曜）、N日後、1/10、朝・夜・夕方、「〜頃」、正午
_WEEKDAYS = "月火水木金土日"
_APPT_DATE = (
    rf"{_DATE}"
    r"|(?P<week>今週|来週|再来週)の?(?P<wday>[月火水木金土日])曜日?"
    r"|(?P<bday>[月火水木金土日])曜日?"
    r"|(?P<later>\d{1,2})日後"
    r"|(?<![\d/])(?P<mm>\d{1,2})/(?P<dd>\d{1,2})(?![\d/])"
)
_APPT_TIME = (
    r"(?:(?P<period>午前|午後|朝|昼|夕方|夜|晩)の?)?(?P<hour>\d{1,2})時(?:(?P<half>半)|(?P<minute>\d{1,2})分)?"
    r"|(?P<chour>\d{1,2}):(?P<cminute>\d{2})"
    r"|(?P<noon>正午|お昼の12時)"
)
_ABOUT = re.compile(r"^\s*(?:頃|ごろ|くらい|ぐらい|前後)")
_AFTERNOON = {"午後", "夕方", "夜", "晩"}
IMPLICIT_PM_MAX = 6   # 「2時に打ち合わせ」のように午前午後がなく1〜6時なら午後と読む（提案に書いて確かめてもらう）

OUTING = "outing"
TASK = "task"
EVENT = "event"

TRANSIT = "transit"
CAR = "automobile"
MODE_LABELS = {TRANSIT: "🚃 電車・公共交通機関", CAR: "🚗 車"}
MODE_SHORT = {TRANSIT: "電車", CAR: "車"}

DEFAULT_DURATION_MINUTES = 60
DEFAULT_BUFFER_MINUTES = 10      # 到着を開始の何分前にするか
ALARM_BEFORE_DEPARTURE = 50      # 家を出る何分前にアラームを鳴らすか
EVENT_ALARM_MINUTES = 15         # 移動のない予定は開始の15分前
TASK_ALARM_TIME = time(8, 0)     # その日にやる用事は当日の朝8時に知らせる

_DIGITS = str.maketrans("０１２３４５６７８９：／〜", "0123456789:/~")
_RANGE = re.compile(r"^\s*(?:から|〜|~|-|ー|－)\s*$")
_SKIP = re.compile(r"メール|送信|@|＠|スクショ|スクリーンショット|画面|検索|調べ|ググ|VS ?Code|開発")
_CUES = re.compile(
    r"予定|入れ|登録|追加|行く|いく|向かう|出かけ|出掛け|訪問|ある|中に|までに|やる|する|しなきゃ|しないと"
    r"|打ち合わせ|会議|病院|会う|待ち合わせ|ランチ|ディナー|食事|飲み|面談|面接|予約|で.+"
)
_TASK_CUES = re.compile(r"中に|までに|やる|やること|タスク|しなきゃ|しないと|しておく|片付け|提出|送る|買う")
_TRAILING = re.compile(
    r"(?:という|の)?予定(?:が|を)?(?:ある|あり)?|(?:を|が)?(?:カレンダーに)?"
    r"(?:入れといて|入れておいて|入れて|登録して|追加して|お願いします|お願い|ください|下さい)|がある|あり|[。!！?？、\s]+$"
)
_BRIEF = re.compile(
    r"^(?P<when>今日|本日|明日|あした|明後日|あさって|(?:\d{4}年)?\d{1,2}月\d{1,2}日)の(?:予定|スケジュール)"
    r"(?:を?教えて|は[?？]?|を?見せて|確認)?(?:ください|下さい)?[。!！?？]*$"
)


@dataclass
class Appointment:
    title: str
    day: date
    start: Optional[time]
    end: Optional[time]
    location: Optional[str]
    kind: str
    note: str = ""   # 読み取りで補ったこと（「2時を午後2時と読みました」など）。提案に表示する

    def to_dict(self):
        data = asdict(self)
        data["day"] = self.day.isoformat()
        data["start"] = self.start.strftime("%H:%M") if self.start else None
        data["end"] = self.end.strftime("%H:%M") if self.end else None
        return data

    @classmethod
    def from_dict(cls, data):
        def clock(value):
            return time.fromisoformat(value) if value else None
        return cls(data["title"], date.fromisoformat(data["day"]), clock(data["start"]), clock(data["end"]),
                   data.get("location"), data["kind"], data.get("note", ""))


@dataclass
class TravelOption:
    mode: str
    minutes: int
    depart: datetime
    alarm: datetime
    destination: str
    maps_url: str
    distance_m: int = 0

    def to_dict(self):
        return {**asdict(self), "depart": self.depart.isoformat(), "alarm": self.alarm.isoformat()}

    @classmethod
    def from_dict(cls, data):
        return cls(**{**data, "depart": datetime.fromisoformat(data["depart"]),
                      "alarm": datetime.fromisoformat(data["alarm"])})


# ── 読み取り ─────────────────────────────────

def parse_briefing(text: str, now: datetime):
    """「今日の予定を教えて」などなら、その日付を返す。"""

    match = _BRIEF.match(text.strip().translate(_DIGITS))
    if not match:
        return None
    when = match.group("when")
    date_match = re.fullmatch(_DATE, when)
    try:
        return _resolve_date(date_match.groupdict(), now) if date_match else None
    except ValueError:
        return None


def _appointment_date(groups: dict, now: datetime) -> date:
    today = now.date()
    if groups.get("wday"):
        monday = today - timedelta(days=today.weekday())
        weeks = {"今週": 0, "来週": 1, "再来週": 2}[groups["week"]]
        return monday + timedelta(weeks=weeks, days=_WEEKDAYS.index(groups["wday"]))
    if groups.get("bday"):
        # 「金曜に」は次に来るその曜日（今日がその曜日なら今日）
        return today + timedelta(days=(_WEEKDAYS.index(groups["bday"]) - today.weekday()) % 7)
    if groups.get("later"):
        return today + timedelta(days=int(groups["later"]))
    if groups.get("mm"):
        candidate = date(today.year, int(groups["mm"]), int(groups["dd"]))
        return candidate if candidate >= today else date(today.year + 1, candidate.month, candidate.day)
    return _resolve_date(groups, now)


def _appointment_time(groups: dict):
    """(時刻, 補ったことの説明) を返す。読めなければ (None, "")。"""

    if groups.get("noon"):
        return time(12, 0), ""
    if groups.get("chour"):
        hour, minute = int(groups["chour"]), int(groups["cminute"])
        return (time(hour, minute), "") if hour < 24 and minute < 60 else (None, "")

    hour = int(groups["hour"])
    minute = 30 if groups.get("half") else int(groups.get("minute") or 0)
    period = groups.get("period")
    note = ""

    if minute >= 60 or hour > 23:
        return None, ""
    if period in _AFTERNOON and 1 <= hour < 12:
        hour += 12
    elif period == "昼" and 1 <= hour <= IMPLICIT_PM_MAX:
        hour += 12
    elif period in ("午前", "朝") and hour == 12:
        hour = 0
    elif period is None and 1 <= hour <= IMPLICIT_PM_MAX:
        note = f"「{hour}時」を午後{hour}時（{hour + 12}:{minute:02d}）と読みました。午前なら「午前{hour}時」と送ってください。"
        hour += 12
    if period and hour > 23:
        return None, ""
    return time(hour % 24, minute), note


def parse_appointment(text: str, now: datetime):
    """予定を入れる依頼なら Appointment を返す。秘書の依頼でなければ None。

    日付が過去の場合は ValueError（利用者に伝えるため）。
    """

    s = text.strip().translate(_DIGITS)

    if len(s) > 200 or "\n" in s or _SKIP.search(s) or _BRIEF.match(s) or not _CUES.search(s):
        return None

    date_match = re.search(_APPT_DATE, s)
    if not date_match:
        return None

    try:
        day = _appointment_date(date_match.groupdict(), now)
    except ValueError:
        return None

    # 時刻は日付より後ろだけを見る（「3月10日」の数字を時刻と取り違えない）
    times = [m for m in re.finditer(_APPT_TIME, s) if m.start() >= date_match.end()]
    start = end = None
    note = ""
    spans = [date_match.span()]

    def span_with_about(match):
        # 「2時頃」の「頃」も一緒に取り除く
        about = _ABOUT.match(s[match.end():])
        return match.start(), match.end() + (about.end() if about else 0)

    if times:
        start, note = _appointment_time(times[0].groupdict())
        if start is None:
            return None
        spans.append(span_with_about(times[0]))
        if len(times) > 1 and _RANGE.match(s[span_with_about(times[0])[1]:times[1].start()]):
            end, _ = _appointment_time(times[1].groupdict())
            if end is not None and end <= start and end.hour < 12:
                end = time(end.hour + 12, end.minute)   # 「2時から4時まで」の4時も午後
            if end is not None and end > start:
                spans.append((times[0].end(), span_with_about(times[1])[1]))
            else:
                end = None

    # 日付と時刻を取り除き、その直後の助詞も落とす
    rest = ""
    position = 0
    for begin, finish in sorted(spans):
        rest += s[position:begin] + "\x00"
        position = max(position, finish)
    rest += s[position:]
    rest = re.sub(r"\x00(?:中に|中|から|まで|に|の|は|、|\s)*", " ", rest)
    rest = rest.replace("カレンダーに", " ")
    rest = re.sub(r"^\s*(?:に|の|から|まで|は|、)\s*", "", rest)
    rest = re.sub(r"^\s*(?:やること|やる事|タスク)[:：は]?\s*", "", rest)

    for _ in range(3):
        rest = _TRAILING.sub("", rest).strip()

    location = None
    title = rest

    place = re.match(r"^(?P<place>[^\s、。]{1,40}?)(?:で|にて)(?P<title>.+)$", rest)
    go = re.match(r"^(?P<place>[^\s、。]{1,40}?)(?:へ|に)(?:行く|いく|向かう|出かける|出掛ける|訪問する?)$", rest)
    if place:
        location, title = place.group("place"), place.group("title")
    elif go:
        location = go.group("place")
        title = location

    title = re.sub(r"^(?:を|が|は)|(?:を|が)$", "", title.strip()).strip()
    title = re.sub(r"^「(.+)」$", r"\1", title).strip()

    if not title:
        return None

    if location:
        kind = OUTING
    elif start is None or _TASK_CUES.search(s):
        kind = TASK
    else:
        kind = EVENT

    if day < now.date() or (start and datetime.combine(day, start) < now.replace(tzinfo=None) and kind != TASK):
        raise ValueError("過去の日時です")

    if kind == OUTING and start is None:
        # 行き先があっても時刻がなければ経路を出せないので、その日の用事として扱う
        kind = TASK

    return Appointment(title[:100], day, start, end, location, kind, note if start else "")


# ── 移動の提案 ───────────────────────────────

def maps_url(origin: str, destination: str, mode: str) -> str:
    flag = "r" if mode == TRANSIT else "d"
    return f"https://maps.apple.com/?saddr={quote(origin)}&daddr={quote(destination)}&dirflg={flag}"


def start_datetime(appointment: Appointment, tz) -> datetime:
    return datetime.combine(appointment.day, appointment.start or time(0, 0), tzinfo=tz)


def travel_options(appointment: Appointment, home: str, route: Callable, tz,
                   buffer_minutes=DEFAULT_BUFFER_MINUTES, alarm_before=ALARM_BEFORE_DEPARTURE):
    """電車と車の2通りを計算する。route(出発地, 行き先, 手段, 到着時刻) -> dict。

    (提案のリスト, 失敗した手段と理由の辞書) を返す。
    """

    arrive = start_datetime(appointment, tz) - timedelta(minutes=buffer_minutes)
    options, errors = [], {}

    for mode in (TRANSIT, CAR):
        try:
            result = route(home, appointment.location, mode, arrive)
            minutes = int(result["minutes"])
        except Exception as e:
            errors[mode] = str(e)[:200]
            continue

        depart = arrive - timedelta(minutes=minutes)
        destination = result.get("to_name") or appointment.location
        options.append(TravelOption(
            mode=mode, minutes=minutes, depart=depart, alarm=depart - timedelta(minutes=alarm_before),
            destination=destination, maps_url=maps_url(home, result.get("to_address") or destination, mode),
            distance_m=int(result.get("distance_m") or 0),
        ))

    return options, errors


# ── 登録内容 ─────────────────────────────────

def event_arguments(appointment: Appointment, tz, option: Optional[TravelOption] = None) -> dict:
    """agent-helper add-event に渡す内容。"""

    if appointment.kind == TASK:
        start = datetime.combine(appointment.day, time(0, 0), tzinfo=tz)
        alarm_after = TASK_ALARM_TIME.hour * 60 + TASK_ALARM_TIME.minute
        return {
            "title": appointment.title, "start": start, "end": start + timedelta(days=1), "all_day": True,
            "location": appointment.location, "alarm_minutes": -alarm_after,
            "notes": "その日のうちにやる用事（AI秘書）",
        }

    start = start_datetime(appointment, tz)
    end = (datetime.combine(appointment.day, appointment.end, tzinfo=tz) if appointment.end
           else start + timedelta(minutes=DEFAULT_DURATION_MINUTES))
    arguments = {"title": appointment.title, "start": start, "end": end, "all_day": False,
                 "location": appointment.location, "alarm_minutes": EVENT_ALARM_MINUTES, "notes": None}

    if option is not None:
        arguments["alarm_minutes"] = int((start - option.alarm).total_seconds() // 60)
        arguments["notes"] = (
            f"移動: {MODE_SHORT[option.mode]}（約{option.minutes}分）。{option.depart:%H:%M}に出発。"
            f"アラームは出発の{ALARM_BEFORE_DEPARTURE}分前（{option.alarm:%H:%M}）。\n経路: {option.maps_url}"
        )

    return arguments


# ── 文章 ────────────────────────────────────

WEEKDAYS = "月火水木金土日"


def day_label(day: date) -> str:
    return f"{day.month}月{day.day}日（{WEEKDAYS[day.weekday()]}）"


def describe_appointment(appointment: Appointment) -> str:
    when = day_label(appointment.day)
    if appointment.start:
        when += f" {appointment.start:%H:%M}"
        if appointment.end:
            when += f"〜{appointment.end:%H:%M}"
    where = f"\n場所: {appointment.location}" if appointment.location else ""
    return f"📅 {when}\n件名: {appointment.title}{where}"


def proposal_text(appointment: Appointment, options, errors, home_set=True) -> str:
    lines = [describe_appointment(appointment)]
    if appointment.note:
        lines.append(f"ℹ️ {appointment.note}")

    if appointment.kind == TASK:
        lines.append(f"\n☑ その日のうちにやる用事として、終日の予定に入れます。当日{TASK_ALARM_TIME:%H:%M}に通知します。")
        return "\n".join(lines)

    if appointment.kind == EVENT:
        lines.append(f"\n⏰ 開始の{EVENT_ALARM_MINUTES}分前に通知します。")
        lines.append("（行き先を書くと経路を提案します。例: 〇〇で打ち合わせ）")
        return "\n".join(lines)

    lines.append("\n🚶 どこかへ行く用事です。移動手段を選んでください。")

    if not home_set:
        lines.append("出発地が未設定のため経路を出せません。/home 住所 で設定してください。")

    for option in options:
        lines.append(
            f"\n{MODE_LABELS[option.mode]}: 約{option.minutes}分（{option.destination}）\n"
            f"　{option.depart:%H:%M} に家を出る → ⏰ アラーム {option.alarm:%H:%M}（出発の{ALARM_BEFORE_DEPARTURE}分前）\n"
            f"　経路: {option.maps_url}"
        )

    for mode, reason in errors.items():
        lines.append(f"\n{MODE_LABELS[mode]}: 経路を計算できませんでした（{reason}）")

    return "\n".join(lines)


def briefing_text(day: date, events: list, tz) -> str:
    """その日の予定を、時刻順の読みやすい文章にする。"""

    if not events:
        return f"📋 {day_label(day)}の予定はありません。"

    timed, all_day = [], []

    for event in events:
        title = event.get("title") or "（無題）"
        if event.get("all_day"):
            all_day.append(f"☑ {title}")
            continue
        start = datetime.fromisoformat(event["start"]).astimezone(tz)
        end = datetime.fromisoformat(event["end"]).astimezone(tz)
        line = f"🕘 {start:%H:%M}〜{end:%H:%M} {title}"
        if event.get("location"):
            line += f"（{event['location']}）"
        travel = next((row for row in (event.get("notes") or "").splitlines() if row.startswith("移動:")), None)
        if travel:
            line += f"\n　{travel.removeprefix('移動: ')}"
        timed.append(line)

    parts = [f"📋 {day_label(day)}の予定（{len(events)}件）"]
    parts += timed
    if all_day:
        parts.append("\nその日のうちにやること:")
        parts += all_day
    return "\n".join(parts)
