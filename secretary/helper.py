"""macos/agent_helper.swift をビルドしたコマンド（agent-helper）を呼ぶ。

場所は AGENT_HELPER、なければ ~/agent/bin/agent-helper。
"""
import json
import os
from datetime import datetime
from pathlib import Path

from agent.process import CommandError, run_command

ROUTE_TIMEOUT_SECONDS = 45
CALENDAR_TIMEOUT_SECONDS = 60


class HelperError(Exception):
    pass


def helper_path() -> Path:
    value = os.getenv("AGENT_HELPER")
    return Path(value) if value else Path.home() / "agent" / "bin" / "agent-helper"


def available() -> bool:
    path = helper_path()
    return path.is_file() and os.access(path, os.X_OK)


def _call(args, timeout):
    try:
        result = run_command([str(helper_path()), *args], timeout=timeout)
    except CommandError as e:
        raise HelperError(str(e)) from None

    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        raise HelperError("agent-helper の結果を読めませんでした") from None


def route(origin: str, destination: str, mode: str, arrive: datetime) -> dict:
    return _call(["route", "--from", origin, "--to", destination, "--mode", mode,
                  "--arrive", arrive.isoformat(timespec="seconds")], ROUTE_TIMEOUT_SECONDS)


def add_event(title, start: datetime, end: datetime, all_day=False, location=None, notes=None,
              alarm_minutes=None, calendar=None) -> dict:
    args = ["add-event", "--title", title, "--start", start.isoformat(timespec="seconds"),
            "--end", end.isoformat(timespec="seconds")]
    if all_day:
        args.append("--all-day")
    if location:
        args += ["--location", location]
    if notes:
        args += ["--notes", notes]
    if alarm_minutes is not None:
        args += ["--alarm-minutes", str(alarm_minutes)]
    if calendar:
        args += ["--calendar", calendar]
    return _call(args, CALENDAR_TIMEOUT_SECONDS)


def events(start: datetime, end: datetime) -> list:
    data = _call(["events", "--from", start.isoformat(timespec="seconds"),
                  "--to", end.isoformat(timespec="seconds")], CALENDAR_TIMEOUT_SECONDS)
    return data.get("events", []) if isinstance(data, dict) else []


OCR_TIMEOUT_SECONDS = 60


def ocr(image_path) -> list:
    """画像の文字を行ごとに返す（macOSのVision）。"""
    data = _call(["ocr", "--image", str(image_path)], OCR_TIMEOUT_SECONDS)
    return [str(line) for line in data.get("lines", [])] if isinstance(data, dict) else []
