# 開発方針（Claude Code向け）

自宅のMac mini（M1、メモリ8GB）で動く、Telegramから操作するアシスタントです。
本番はローカルLLM（Ollama の qwen2.5）で動き、外部のAIサービスへ依頼内容を送らないことを基本とします。

## 構成
- `main.py` 本番Bot。受け付けた依頼を `jobs.py` のキューで1件ずつ処理する
- `agent/` 計画（`planner.py`、振り分けは `routing.py`、学習ルールは `learned_rules.py`）と実行
- `agent/loop.py` 実行ループ（hard と「じっくり」の依頼を1手ずつ進める。承認が必要な手で止まる）
- `tools/` macOSの操作（AppleScriptなど）。外部コマンドは `agent/process.py` の `run_command` を使う
- `store.py` SQLite（承認待ち、予約、実行ログ、学習ルール、設定）
- `voice.py`、`speech.py` 音声メモの文字起こしと読み上げ（Mac内で処理）
- `secretary/` AI秘書（予定の読み取り、用事の種類、電車と車の経路、1日の予定）。macOSのカレンダーと地図は `macos/agent_helper.swift`（EventKit、MapKit）を `secretary/helper.py` から呼ぶ
- `assistant/` アシスタント機能（タスク、ブリーフィング、情報収集など）。`features/` に1機能1ファイル。データは `state/assistant.db`。main.py とのつなぎ目は `assistant/__init__.py` だけ
- `ops/` 運用。Ops Bot（LLMなし）、デプロイのrunner、開発ループ `devloop.py`

## 守ること
- テストは `python -m pytest -q`。変更には必ずテストを付け、全件成功させる
- macOSの操作、Telegram、Ollama、外部コマンドはテストでモックする（CIはLinux）
- 承認ボタンの対象（`mail_send`、`calendar_add` など）を減らしたり、承認を省いたりしない
- 外部コマンドへ値を渡す時は、シェルや AppleScript のソースに埋め込まず引数で渡す
- 依頼文、メール本文、トークンをログや例外メッセージに出さない
- `.env`、`~/agent/state`、トークン類は読まない・作らない
- 新しい依存はなるべく増やさない（8GBのMacで動かすため）。増やす場合は理由を要約に書く
- 利用者向けのメッセージとコメントは日本語。コミットタイトルは英語のConventional Commits

## 書き方
- 既存の関数やパターン（`run_command`、`store` のメソッド、テストの偽物の作り方）に合わせる
- 小さく変更する。依頼と関係のない整理はしない
- Macの実機でしか確かめられない点は、要約に「実機確認が必要」と書く
