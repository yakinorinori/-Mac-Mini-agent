"""機能の型。各機能は Feature を1つ作り、features/__init__.py の一覧に加える。"""
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional


@dataclass
class DailyJob:
    """毎日決まった時刻に1回だけ動く処理。時刻は設定（kv）で変えられる。"""
    name: str
    setting: str                      # 時刻を入れる kv のキー。値がなければ default、"off" なら動かない
    default: Optional[str]            # "HH:MM"。None なら設定するまで動かない
    run: Callable[[], Awaitable[None]]
    weekday: Optional[int] = None     # 0=月曜 … 6=日曜。None なら毎日


@dataclass
class Feature:
    name: str
    # 依頼文を処理したら True。message.reply_text で返信する
    handle: Optional[Callable[..., Awaitable[bool]]] = None
    # ボタン（callback_data "as:<name>:<payload>"）
    on_callback: Optional[Callable[..., Awaitable[None]]] = None
    # Telegramのコマンド名 → async (update, context)
    commands: dict = field(default_factory=dict)
    jobs: list = field(default_factory=list)
    # 毎分呼ばれる処理（会議前のお知らせなど）。async (now)
    tick: Optional[Callable[..., Awaitable[None]]] = None
    # 朝のブリーフィング（/brief と「今日の予定」）に添える文章。async (day) -> str | None
    briefing: Optional[Callable[..., Awaitable[Optional[str]]]] = None
    # 写真（レシートなど）。async (message, path) -> bool
    handle_photo: Optional[Callable[..., Awaitable[bool]]] = None
    # ボタンを押した後もボタンを残す（チェックリストのように、同じメッセージを書き換える機能）
    keep_markup: bool = False
    # 音声（「1つ目で」「取り消して」「はい」）でも選んでよいボタンの操作名（callback_data の payload の先頭）。
    # Mac内の記録だけを変える操作に限る。カレンダー登録や送信など承認が必要な操作は入れない（ボタンだけ）
    voice_actions: tuple = ()
    help: str = ""
