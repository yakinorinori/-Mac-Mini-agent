"""機能の一覧。依頼文は上から順に試し、最初に処理した機能で止まる。"""
from assistant.features import briefing, news, notes, tasks

FEATURES = [
    tasks.FEATURE,
    briefing.FEATURE,
    news.FEATURE,
    notes.FEATURE,
]
