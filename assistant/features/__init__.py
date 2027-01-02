"""機能の一覧。依頼文は上から順に試し、最初に処理した機能で止まる。"""
from assistant.features import briefing, tasks

FEATURES = [
    tasks.FEATURE,
    briefing.FEATURE,
]
