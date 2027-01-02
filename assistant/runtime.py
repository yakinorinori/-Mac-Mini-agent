"""アシスタント機能が共有するもの（データベース、Telegramへの送信、ローカルLLM、時刻）。

main.py が起動時に setup() で設定する。テストでは RT の中身を差し替える。
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional


@dataclass
class Runtime:
    db: Any = None                      # assistant.db.Database
    bot: Any = None                     # telegram.Bot（定期実行の送信に使う）
    planner: Any = None                 # agent.planner.Planner（ローカルLLMのクライアント）
    helper: Any = None                  # secretary.helper（カレンダー）
    calendar: Callable[[], Optional[str]] = lambda: None  # 登録先のカレンダー名（AI秘書の /calendar）
    owner: Callable[[], Optional[int]] = lambda: None
    allowed: frozenset = field(default_factory=frozenset)
    clock: Callable[[], datetime] = lambda: datetime.now().astimezone()

    def now(self) -> datetime:
        return self.clock()

    @property
    def tz(self):
        return self.now().tzinfo


RT = Runtime()


async def notify(text: str, reply_markup=None):
    """持ち主へ送る（定期実行から使う）。送れなければ False。"""

    owner = RT.owner()

    if owner is None or RT.bot is None:
        return False

    await RT.bot.send_message(chat_id=owner, text=text, reply_markup=reply_markup)
    if reply_markup is not None:
        from assistant import choices  # 循環importを避けるためここで読む
        choices.remember(reply_markup)  # 定期の通知のボタン（「✅ やった」など）も音声で選べるように
    return True


def helper_available() -> bool:
    return RT.helper is not None and RT.helper.available()
