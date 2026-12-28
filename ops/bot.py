"""運用専用のTelegram Bot。LLMやツールを読み込まず、固定のコマンドだけを受け付ける。"""
import asyncio
import json
import os
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    filters,
)

from approvals import DEFAULT_TTL_SECONDS, ApprovalStore
from config import ALLOWED_TELEGRAM_USER_IDS, TOKEN
from heartbeat import current_commit, write_heartbeat
from ops import devloop, mljobs, system
from ops.deploy import default_paths, is_valid_branch, link_target
from store import DB_NAME, summarize_runs

MONITOR_INTERVAL_SECONDS = 60
# 今の本番Botは計画中に処理が止まることがあるので、長めに判定する
HEARTBEAT_STALE_SECONDS = 300
# これより長く残る反映の記録は、中断の可能性があるとして通知する
DEPLOY_STUCK_SECONDS = 20 * 60
MEMORY_FREE_ALERT_PERCENT = 10
DISK_FREE_ALERT_GB = 5
MAX_MESSAGE_LENGTH = 3500

RESTART_TARGETS = ("prod", "ops", "remote-control")

APPROVE = "ops_approve"
REJECT = "ops_reject"

HELP = """運用コマンド:
/stats 直近7日の経路ごとの件数と所要時間
/status 各プロセス、コミット、メモリ、ディスク、CI
/logs prod|staging|ops|runner|remote-control 直近のログ
/deploy mainの最新を本番へ反映（承認あり）
/rollback 直前のリリースへ戻す（承認あり）
/deploy_staging ブランチ名 stagingへ反映（承認あり）
/stop_staging stagingを停止
/stop_prod 本番Botを停止（承認あり）
/start_prod 本番Botを再開（承認あり）
/restart prod|ops|remote-control 再起動（承認あり）

開発ループ:
/dev 依頼文 Claude Codeで実装→テスト→PR作成（マージは別途指示）
/dev_status 開発の進み具合と待機中の件数
/dev_cancel 実行中と待機中の開発を取り消す

実験（~/agent/experiments.toml に登録したもの）:
/jobs 登録済みの実験と状況
/job_run 名前 実験を始める
/job_status 実行中の実験の経過と指標
/job_stop 実行中と待機中の実験を止める"""

approvals = ApprovalStore()


def build_filter(allowed_user_ids):
    return filters.ChatType.PRIVATE & filters.User(user_id=allowed_user_ids)


def enqueue(action: str, **fields):
    """runnerへの要求を置く。書きかけを読まれないよう、完成してから移動する。"""

    requests = system.state_dir() / "requests"
    requests.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{secrets.token_hex(4)}.json"
    temporary = system.state_dir() / f".{name}.tmp"
    temporary.write_text(json.dumps({"action": action, **fields}), encoding="utf-8")
    os.replace(temporary, requests / name)


def collect_status() -> str:
    """現在の状態を文章にする。時間のかかる処理を含むのでスレッドで呼ぶ。"""

    lines = []

    for target in ("prod", "staging", "ops", "remote-control"):
        state = system.service_state(target)
        heartbeat = system.read_heartbeat(target)

        if state["running"]:
            label = f"稼働中 pid={state['pid']}"
        elif system.stop_marker(target).exists():
            label = "停止中（指示による）"
        else:
            label = "停止" if state["loaded"] else "未登録"

        if target == "remote-control":
            lines.append(f"{target}: {label}")
            continue

        detail = (
            f"{heartbeat.get('commit', '?')}、応答 {system.age_text(heartbeat['time'])}"
            if heartbeat else "記録なし"
        )
        lines.append(f"{target}: {label}（{detail}）")

    paths = default_paths()
    previous = link_target(paths.previous)
    lines.append(f"戻せるリリース: {previous[:7] if previous else 'なし'}")

    if paths.journal.exists():
        lines.append("反映を処理中です")

    memory = system.memory_free_percent()
    lines.append(f"メモリ空き: {memory}%" if memory is not None else "メモリ空き: 取得できません")

    swap = system.swap_usage()
    if swap:
        lines.append(f"スワップ: {swap}")

    lines.append(f"ディスク空き: {system.disk_free_gb():.1f}GB")

    github = system.github_main_status()
    lines.append(
        f"GitHub main: {github['commit']}（CI: {github['ci']}）"
        if github else "GitHub main: 取得できません"
    )

    return "\n".join(lines)


def check_health() -> set[str]:
    """通知すべき問題の集合を返す。"""

    problems = set()
    journal = default_paths().journal

    try:
        deploying = True
        if time.time() - journal.stat().st_mtime > DEPLOY_STUCK_SECONDS:
            problems.add("反映の処理が終わっていない可能性があります")
    except OSError:
        deploying = False

    if not deploying and not system.stop_marker("prod").exists():
        state = system.service_state("prod")
        heartbeat = system.read_heartbeat("prod")

        if not state["running"]:
            problems.add("本番Botが停止しています")
        elif heartbeat is None or time.time() - heartbeat["time"] > HEARTBEAT_STALE_SECONDS:
            problems.add("本番Botの応答記録が更新されていません")

    if system.plist_path("remote-control").exists() and not system.service_state("remote-control")["running"]:
        problems.add("Remote Controlが停止しています")

    memory = system.memory_free_percent()
    if memory is not None and memory < MEMORY_FREE_ALERT_PERCENT:
        problems.add(f"メモリの空きが{MEMORY_FREE_ALERT_PERCENT}%未満です")

    if system.disk_free_gb() < DISK_FREE_ALERT_GB:
        problems.add(f"ディスクの空きが{DISK_FREE_ALERT_GB}GB未満です")

    return problems


def alert_messages(previous: set[str], current: set[str]) -> list[str]:
    """変化があった時だけ通知する。"""

    messages = [f"⚠️ {problem}" for problem in sorted(current - previous)]
    messages += [f"✅ 解消しました: {problem}" for problem in sorted(previous - current)]
    return messages


async def notify_all(bot, text):
    for user_id in ALLOWED_TELEGRAM_USER_IDS:
        try:
            await bot.send_message(chat_id=user_id, text=text)
        except Exception as e:
            print("[Ops] 通知エラー:", type(e).__name__)


async def monitor_loop(bot):
    known_problems = set()
    commit = await asyncio.to_thread(current_commit)

    while True:
        try:
            write_heartbeat(system.state_dir(), "ops", commit)
            current = await asyncio.to_thread(check_health)

            for message in alert_messages(known_problems, current):
                await notify_all(bot, message)

            known_problems = current

            for target in system.LABELS:
                await asyncio.to_thread(system.rotate_log, system.log_path(target))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("[Ops] 監視エラー:", type(e).__name__)

        await asyncio.sleep(MONITOR_INTERVAL_SECONDS)


async def show_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP)


STATS_DAYS = 7


def stats_text(rows) -> str:
    if not rows:
        return f"直近{STATS_DAYS}日の記録はありません。"

    lines = [f"直近{STATS_DAYS}日（計画/実行の平均秒数）"]

    for row in rows:
        model = f" {row['model']}" if row["model"] else ""
        failed = f" 失敗{row['failed']}" if row["failed"] else ""
        lines.append(
            f"{row['route']}{model}: {row['count']}件 "
            f"計画{row['plan_seconds']:.1f} 実行{row['run_seconds']:.1f}{failed}"
        )

    return "\n".join(lines)


async def show_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    since = time.time() - STATS_DAYS * 86400
    rows = await asyncio.to_thread(summarize_runs, system.state_dir() / DB_NAME, since)
    await update.message.reply_text(stats_text(rows))


async def show_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(await asyncio.to_thread(collect_status))


async def show_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = context.args[0] if len(context.args) == 1 else None

    if target not in system.LABELS:
        await update.message.reply_text("使い方: /logs prod|staging|ops|runner|remote-control|devloop|mljob")
        return

    text = await asyncio.to_thread(system.tail_log, target)
    await update.message.reply_text(text[-MAX_MESSAGE_LENGTH:] or "ログはありません。")


async def _request_approval(update: Update, action: tuple[str, str], description: str):
    approval_id = approvals.add(action, description, update.effective_user.id)
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ 実行", callback_data=f"{APPROVE}:{approval_id}"),
        InlineKeyboardButton("🚫 中止", callback_data=f"{REJECT}:{approval_id}"),
    ]])
    await update.message.reply_text(
        f"{description}\n実行しますか？（{DEFAULT_TTL_SECONDS // 60}分で無効になります）",
        reply_markup=buttons,
    )


async def request_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _request_approval(update, ("stop", "prod"), "本番Botを停止します。")


async def request_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _request_approval(update, ("start", "prod"), "本番Botを再開します。")


async def request_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = context.args[0] if len(context.args) == 1 else None

    if target not in RESTART_TARGETS:
        await update.message.reply_text("使い方: /restart prod|ops|remote-control")
        return

    await _request_approval(update, ("restart", target), f"{target} を再起動します。")


async def request_deploy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    github = await asyncio.to_thread(system.github_main_status)

    if github is None:
        await update.message.reply_text("GitHubからmainの状態を取得できません。")
        return

    if github["ci"] != "success":
        await update.message.reply_text(
            f"main（{github['commit']}）のCIが成功していないので反映できません（{github['ci']}）。"
        )
        return

    current = link_target(default_paths().prod)

    if current == github["sha"]:
        await update.message.reply_text(f"{github['commit']} は反映済みです。")
        return

    await _request_approval(
        update,
        ("deploy", github["sha"]),
        f"本番を {current[:7] if current else 'なし'} から {github['commit']} へ更新します。",
    )


async def request_rollback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    paths = default_paths()
    previous = link_target(paths.previous)

    if not previous:
        await update.message.reply_text("戻せるリリースがありません。")
        return

    current = link_target(paths.prod)
    await _request_approval(
        update,
        ("rollback", previous),
        f"本番を {current[:7] if current else 'なし'} から {previous[:7]} へ戻します。",
    )


async def request_deploy_staging(update: Update, context: ContextTypes.DEFAULT_TYPE):
    branch = context.args[0] if len(context.args) == 1 else None

    if not is_valid_branch(branch):
        await update.message.reply_text("使い方: /deploy_staging ブランチ名")
        return

    if not (system.state_dir() / "staging.env").is_file():
        await update.message.reply_text("staging.env がありません。先にMac miniで作成してください。")
        return

    await _request_approval(
        update,
        ("deploy_staging", branch),
        f"stagingへ {branch} を反映します。stagingはこのMac上で実際に操作を実行できます。",
    )


def dev_task_text(message_text: str) -> str:
    """「/dev 依頼文」から依頼文を取り出す。改行を保つため引数ではなく本文から切り出す。"""

    head, _, rest = (message_text or "").partition(" ")
    if "\n" in head:
        head, _, extra = head.partition("\n")
        rest = extra + (" " + rest if rest else "")
    return rest.strip()


async def request_dev(update: Update, context: ContextTypes.DEFAULT_TYPE):
    task = dev_task_text(update.message.text)

    if not devloop.valid_task(task):
        await update.message.reply_text(
            f"使い方: /dev 依頼文（1〜{devloop.MAX_TASK_LENGTH}文字。改行も使えます）\n"
            "例: /dev /stats に学習ルールの経路の件数も出す"
        )
        return

    paths = devloop.default_paths()
    ahead = len(devloop.pending_requests(paths)) + (1 if devloop.read_status(paths) else 0)
    job_id = devloop.enqueue(paths, task)
    await update.message.reply_text(
        f"🛠 開発依頼を受け付けました（{job_id}、前に{ahead}件）。\n"
        "Claude Codeが実装とテストを行い、PRを作ったら通知します。マージは指示があるまで行いません。"
    )


async def show_dev_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    paths = devloop.default_paths()
    status = devloop.read_status(paths)
    waiting = len(devloop.pending_requests(paths))

    if status:
        text = (
            f"🛠 実行中: {status.get('task')}\n"
            f"段階: {status.get('phase')}（{status.get('round')}/{devloop.MAX_ROUNDS}回目）、"
            f"開始 {system.age_text(status.get('started', time.time()))}"
        )
    else:
        text = "実行中の開発はありません。"

    await update.message.reply_text(f"{text}\n待機中: {waiting}件")


async def cancel_dev(update: Update, context: ContextTypes.DEFAULT_TYPE):
    paths = devloop.default_paths()
    running = devloop.read_status(paths)
    removed = devloop.request_cancel(paths)
    lines = []

    if running:
        lines.append(f"実行中の開発を止めています: {running.get('task')}（止まったら通知します）")
    if removed:
        lines.append(f"待機中の開発を{removed}件取り消しました。")

    await update.message.reply_text("\n".join(lines) or "取り消せる開発はありません。")


def _experiments_or_error():
    try:
        return mljobs.load_experiments(mljobs.default_paths().config), None
    except mljobs.ConfigError as e:
        return {}, f"⚠️ 実験の設定に誤りがあります: {e}"


async def list_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    paths = mljobs.default_paths()
    experiments, error = _experiments_or_error()

    if error:
        await update.message.reply_text(error)
        return
    if not experiments:
        await update.message.reply_text(
            f"登録された実験はありません。Mac miniの {paths.config} に書いてください（書き方は ops/mljobs.py）。"
        )
        return

    status = mljobs.read_status(paths)
    lines = ["🧪 登録済みの実験:"]
    for name, experiment in experiments.items():
        running = " ← 実行中" if status and status.get("name") == name else ""
        lines.append(f"・{name}（上限 {mljobs.minutes_text(experiment.timeout_minutes * 60)}）{running}")
    lines.append(f"待機中: {len(mljobs.pending_requests(paths))}件。/job_run 名前 で始めます。")
    await update.message.reply_text("\n".join(lines))


async def run_job(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = (context.args[0] if context and context.args else "").strip()
    experiments, error = _experiments_or_error()

    if error:
        await update.message.reply_text(error)
        return
    if name not in experiments:
        await update.message.reply_text("使い方: /job_run 名前（登録済みの名前は /jobs で確認）")
        return

    paths = mljobs.default_paths()
    ahead = len(mljobs.pending_requests(paths)) + (1 if mljobs.read_status(paths) else 0)
    mljobs.enqueue(paths, name)
    await update.message.reply_text(f"🧪 実験 {name} を受け付けました（前に{ahead}件）。始まったら通知します。")


async def show_job_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    paths = mljobs.default_paths()
    status = mljobs.read_status(paths)
    waiting = len(mljobs.pending_requests(paths))

    if not status:
        await update.message.reply_text(f"実行中の実験はありません。待機中: {waiting}件")
        return

    name = status.get("name", "")
    experiments, _ = _experiments_or_error()
    log_text = mljobs.tail(mljobs.log_path(paths, name), 200)
    metrics = mljobs.latest_metrics(experiments[name], log_text) if name in experiments else {}
    elapsed = mljobs.minutes_text(time.time() - status.get("started", time.time()))
    last = system.redact(mljobs.tail(mljobs.log_path(paths, name), 5))
    await update.message.reply_text(
        f"🧪 実行中: {name}（{elapsed}）\n{mljobs.format_metrics(metrics)}\n待機中: {waiting}件\n\n最後のログ:\n{last[-1500:]}"
    )


async def stop_job(update: Update, context: ContextTypes.DEFAULT_TYPE):
    paths = mljobs.default_paths()
    running = mljobs.read_status(paths)
    removed = mljobs.request_cancel(paths)
    lines = []

    if running:
        lines.append(f"実験 {running.get('name')} を止めています（止まったら通知します）。")
    if removed:
        lines.append(f"待機中の実験を{removed}件取り消しました。")

    await update.message.reply_text("\n".join(lines) or "止められる実験はありません。")


async def stop_staging(update: Update, context: ContextTypes.DEFAULT_TYPE):
    enqueue("stop_staging")
    await update.message.reply_text("stagingの停止を受け付けました。")


def stop_prod():
    system.stop_marker("prod").touch()

    try:
        system.stop_service("prod")
    except Exception:
        if system.service_state("prod")["running"]:
            system.stop_marker("prod").unlink(missing_ok=True)
        raise


def start_prod():
    system.start_service("prod")
    system.stop_marker("prod").unlink(missing_ok=True)


async def run_action(message, action: tuple[str, str]):
    operation, target = action

    if operation == "stop":
        await asyncio.to_thread(stop_prod)
        await message.reply_text("🛑 本番Botを停止しました。")
    elif operation == "start":
        await asyncio.to_thread(start_prod)
        await message.reply_text("▶️ 本番Botを再開しました。/status で確認できます。")
    elif operation == "deploy":
        enqueue("deploy", sha=target)
        await message.reply_text("反映を受け付けました。数分かかることがあります。結果は通知します。")
    elif operation == "rollback":
        enqueue("rollback")
        await message.reply_text("切り戻しを受け付けました。結果は通知します。")
    elif operation == "deploy_staging":
        enqueue("deploy_staging", branch=target)
        await message.reply_text("stagingへの反映を受け付けました。結果は通知します。")
    elif operation == "restart" and target == "ops":
        # 自分自身を再起動すると以降は返信できないので、先に伝える
        await message.reply_text("🔄 Ops Botを再起動します。起動後に通知します。")
        await asyncio.to_thread(system.restart_service, target)
    elif operation == "restart":
        await asyncio.to_thread(system.restart_service, target)
        await message.reply_text(f"🔄 {target} を再起動しました。/status で確認できます。")
    else:
        raise ValueError("未知の操作です")


async def _acknowledge(query):
    try:
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        print("[Ops] ボタン更新エラー:", type(e).__name__)


async def on_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id

    if user_id not in ALLOWED_TELEGRAM_USER_IDS:
        await query.answer()
        return

    decision, _, approval_id = query.data.partition(":")
    pending = approvals.take(approval_id, user_id)

    await _acknowledge(query)

    if pending is None:
        await query.message.reply_text("この確認はすでに処理済みか、期限切れです。実行していません。")
        return

    if decision != APPROVE:
        await query.message.reply_text("🚫 中止しました。実行していません。")
        return

    try:
        await run_action(query.message, pending.plan)
    except Exception as e:
        print("[Ops] 操作エラー:", type(e).__name__)
        await query.message.reply_text(f"⚠️ 失敗しました: {system.redact(str(e))[:MAX_MESSAGE_LENGTH]}")


async def _on_start(app):
    await notify_all(app.bot, "🟢 Ops Botが起動しました。/status で状態を確認できます。")
    app.bot_data["monitor"] = asyncio.create_task(monitor_loop(app.bot))


async def _on_stop(app):
    task = app.bot_data.get("monitor")
    if task:
        task.cancel()


def build_application():
    allowed = build_filter(ALLOWED_TELEGRAM_USER_IDS)
    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .post_init(_on_start)
        .post_shutdown(_on_stop)
        .build()
    )

    for name, handler in [
        ("start", show_help),
        ("help", show_help),
        ("status", show_status),
        ("stats", show_stats),
        ("logs", show_logs),
        ("stop_prod", request_stop),
        ("start_prod", request_start),
        ("restart", request_restart),
        ("deploy", request_deploy),
        ("rollback", request_rollback),
        ("deploy_staging", request_deploy_staging),
        ("stop_staging", stop_staging),
        ("dev", request_dev),
        ("dev_status", show_dev_status),
        ("dev_cancel", cancel_dev),
        ("jobs", list_jobs),
        ("job_run", run_job),
        ("job_status", show_job_status),
        ("job_stop", stop_job),
    ]:
        app.add_handler(CommandHandler(name, handler, filters=allowed))

    app.add_handler(CallbackQueryHandler(on_decision, pattern=f"^({APPROVE}|{REJECT}):"))

    return app


def main():
    if not ALLOWED_TELEGRAM_USER_IDS:
        raise SystemExit("ALLOWED_TELEGRAM_USER_IDS が未設定のため起動しません。")

    print("Ops Bot起動")
    build_application().run_polling()


if __name__ == "__main__":
    main()
