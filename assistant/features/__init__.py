"""機能の一覧。依頼文は上から順に試し、最初に処理した機能で止まる。"""
from assistant.features import briefing, departure, drafts, expenses, news, notes, prebrief, routines, tasks, timeblock

FEATURES = [
    # 返信案は「次のメッセージ」を受け取ることがあるので最初に試す
    drafts.FEATURE,
    # 「毎週火曜にゴミ出しをリマインドして」をタスクにしないよう、定期リマインダーをタスクより先に試す
    routines.FEATURE,
    # 「3番を予定に入れて」をタスクの追加と取り違えないよう、タスクより先に試す
    timeblock.FEATURE,
    tasks.FEATURE,
    briefing.FEATURE,
    news.FEATURE,
    notes.FEATURE,
    prebrief.FEATURE,
    departure.FEATURE,
    expenses.FEATURE,
]
