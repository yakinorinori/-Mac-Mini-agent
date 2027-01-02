"""「来週の月曜」「金曜まで」「月末」などの期限を日付にする（LLMを使わない）。"""
import calendar
import re
from datetime import date, timedelta

DIGITS = str.maketrans("０１２３４５６７８９：／", "0123456789:/")
WEEKDAY = "月火水木金土日"

_PATTERNS = [
    ("ymd", re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")),
    ("md", re.compile(r"(\d{1,2})月(\d{1,2})日")),
    ("slash", re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")),
    ("relative", re.compile(r"今日|本日|明日|あした|明後日|あさって")),
    ("week_day", re.compile(r"(今週|来週|再来週)の?([月火水木金土日])曜(?:日)?")),
    ("weekday", re.compile(r"([月火水木金土日])曜(?:日)?")),
    ("days_later", re.compile(r"(\d{1,3})日後")),
    ("week_end", re.compile(r"(今週|来週)(?:中|末|いっぱい)")),
    ("month_end", re.compile(r"(今月|来月)(?:中|末|いっぱい)|月末")),
]
_RELATIVE = {"今日": 0, "本日": 0, "明日": 1, "あした": 1, "明後日": 2, "あさって": 2}


def _future_month_day(today: date, month: int, day: int) -> date:
    candidate = date(today.year, month, day)
    return candidate if candidate >= today else date(today.year + 1, month, day)


def parse_due(text: str, today: date):
    """最初に見つかった期限の (日付, (開始, 終了)) を返す。なければ (None, None)。"""

    s = text.translate(DIGITS)
    best = None

    for kind, pattern in _PATTERNS:
        match = pattern.search(s)
        if match and (best is None or match.start() < best[1].start()):
            best = (kind, match)

    if best is None:
        return None, None

    kind, m = best
    monday = today - timedelta(days=today.weekday())

    try:
        if kind == "ymd":
            value = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        elif kind == "md":
            value = _future_month_day(today, int(m.group(1)), int(m.group(2)))
        elif kind == "slash":
            value = _future_month_day(today, int(m.group(1)), int(m.group(2)))
        elif kind == "relative":
            value = today + timedelta(days=_RELATIVE[m.group(0)])
        elif kind == "week_day":
            weeks = {"今週": 0, "来週": 1, "再来週": 2}[m.group(1)]
            value = monday + timedelta(weeks=weeks, days=WEEKDAY.index(m.group(2)))
        elif kind == "weekday":
            ahead = (WEEKDAY.index(m.group(1)) - today.weekday()) % 7
            value = today + timedelta(days=ahead)
        elif kind == "days_later":
            value = today + timedelta(days=int(m.group(1)))
        elif kind == "week_end":
            value = monday + timedelta(weeks=0 if m.group(1) == "今週" else 1, days=6)
        else:  # month_end
            year, month = today.year, today.month
            if m.group(1) == "来月":
                year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            value = date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        return None, None

    return value, m.span()


def day_label(value: date) -> str:
    return f"{value.month}月{value.day}日（{WEEKDAY[value.weekday()]}）"
