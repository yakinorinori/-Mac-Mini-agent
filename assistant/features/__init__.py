"""機能の一覧。依頼文は上から順に試し、最初に処理した機能で止まる。"""
from assistant.features import briefing, drafts, expenses, news, notes, prebrief, routines, tasks

FEATURES = [
    # 返信案は「次のメッセージ」を受け取ることがあるので最初に試す
    drafts.FEATURE,
    tasks.FEATURE,
    briefing.FEATURE,
    news.FEATURE,
    notes.FEATURE,
    prebrief.FEATURE,
    routines.FEATURE,
    expenses.FEATURE,
]
