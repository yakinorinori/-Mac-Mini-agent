"""Ops Botの /dev で受けた開発依頼を、Claude Codeで実装→テスト→PR作成まで進める。

launchdが state/dev-requests に依頼が置かれた時に起動し、1件ずつ処理して終了する。
デプロイ用のrunnerとは別に動くので、長い開発中も /deploy や /rollback は止まらない。

1件の流れ:
  1. ~/agent/dev のクローンを更新し、origin/main から作業用のworktreeとブランチを作る
  2. `claude -p` で実装させる（サブスクリプションで実行。APIキーやトークンは渡さない）
  3. ループ側でテストを実行し、失敗したら結果を渡して同じ会話で直させる（最大 MAX_ROUNDS 回）
  4. ループ側でコミット、push、PR作成。テストが通らなければ下書きPRにする
  5. 結果をTelegramへ通知。マージは今までどおり利用者が判断する

Claude Codeには、ファイルの編集とテスト、gitの閲覧だけを許す。push、PR作成、ネットワークは許さない。
"""
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from agent.process import CommandError, run_command
from ops import system
from ops.deploy import REMOTE_URL

MAX_ROUNDS = 3
MAX_TURNS = 80
ROUND_TIMEOUT_SECONDS = 40 * 60
TEST_TIMEOUT_SECONDS = 10 * 60
INSTALL_TIMEOUT_SECONDS = 15 * 60
GIT_TIMEOUT_SECONDS = 300
MAX_TASK_LENGTH = 2000
TEST_TAIL_CHARS = 6000
POLL_SECONDS = 5
BASE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
DEFAULT_TITLE = "chore: changes from dev loop"

ALLOWED_TOOLS = [
    "Read", "Edit", "Write", "Glob", "Grep", "TodoWrite",
    "Bash(python -m pytest)", "Bash(python -m pytest *)",
    "Bash(git status)", "Bash(git status *)",
    "Bash(git diff)", "Bash(git diff *)",
    "Bash(git log *)", "Bash(git show *)",
    "Bash(ls *)",
]
DISALLOWED_TOOLS = [
    "Bash(git push *)", "Bash(git commit *)", "Bash(git reset *)", "Bash(git checkout *)",
    "Bash(git switch *)", "Bash(git worktree *)", "Bash(gh *)", "Bash(curl *)", "Bash(wget *)",
    "Bash(launchctl *)", "Bash(pip *)", "Bash(rm -rf *)", "WebFetch", "WebSearch",
]

SYSTEM_PROMPT = """あなたはMac miniの自宅アシスタント（Telegram Bot）の開発者です。
- リポジトリの CLAUDE.md の方針に従ってください。
- 依頼を実装し、必要なテストを追加・更新してください。
- `python -m pytest -q` が全件成功するまで修正してください。
- git commit、push、PR作成、ブランチの切り替えはしないでください（実行側で行います）。
- 秘密情報（.env、トークン、~/agent/state）は読まないでください。
- 判断に迷う点は、安全側を選び、最後の要約に書いてください。
- 最後に必ず次の形式で答えてください:
TITLE: <英語のConventional Commits形式のコミットタイトル>
<日本語で3〜8行の変更内容。確認が必要な点や、Macの実機でしか確かめられない点も書く>"""

_TITLE = re.compile(r"^\s*TITLE:\s*(.+?)\s*$", re.MULTILINE)


class Cancelled(Exception):
    """利用者が /dev_cancel で取り消した。"""


@dataclass
class DevPaths:
    root: Path

    @property
    def state(self): return self.root / "state"
    @property
    def queue(self): return self.state / "dev-requests"
    @property
    def status(self): return self.state / "devloop.json"
    @property
    def cancel(self): return self.state / "devloop.cancel"
    @property
    def lock(self): return self.state / "devloop.lock"
    @property
    def repo(self): return self.root / "dev"
    @property
    def worktrees(self): return self.root / "worktrees"
    @property
    def venv(self): return self.root / "devloop-venv"


def default_paths() -> DevPaths:
    return DevPaths(system.state_dir().parent)


def new_job_id(now=None) -> str:
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(now))
    return f"{stamp}-{secrets.token_hex(2)}"


def valid_task(task) -> bool:
    return isinstance(task, str) and 0 < len(task.strip()) <= MAX_TASK_LENGTH


def enqueue(paths: DevPaths, task: str, now=None) -> str:
    """依頼を置く。書きかけを読まれないよう、完成してから移動する。"""

    if not valid_task(task):
        raise ValueError(f"依頼は1〜{MAX_TASK_LENGTH}文字にしてください")

    job_id = new_job_id(now)
    paths.queue.mkdir(parents=True, exist_ok=True)
    temporary = paths.state / f".dev-{job_id}.tmp"
    temporary.write_text(json.dumps({"id": job_id, "task": task.strip()}, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, paths.queue / f"{time.time_ns()}-{job_id}.json")
    return job_id


def pending_requests(paths: DevPaths) -> list[Path]:
    return sorted(p for p in paths.queue.glob("*.json") if p.is_file()) if paths.queue.exists() else []


def read_status(paths: DevPaths):
    try:
        return json.loads(paths.status.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def request_cancel(paths: DevPaths) -> int:
    """待機中の依頼を消し、実行中の依頼に取り消しを伝える。消した件数を返す。"""

    removed = 0

    for path in pending_requests(paths):
        path.unlink(missing_ok=True)
        removed += 1

    if read_status(paths):
        paths.cancel.touch()

    return removed


def build_prompt(task: str) -> str:
    return f"次の依頼を実装してください。\n\n依頼:\n{task}"


def retry_prompt(test_output: str) -> str:
    return (
        "実行側で `python -m pytest -q` を実行したところ失敗しました。原因を調べて修正してください。"
        f"最後は同じ形式（TITLE: から始まる要約）で答えてください。\n\n```\n{test_output[-TEST_TAIL_CHARS:]}\n```"
    )


def parse_claude_output(stdout: str) -> dict:
    """`--output-format json` の結果を読む。形式が違っても落ちないようにする。"""

    try:
        data = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except (ValueError, IndexError):
        data = {}

    if not isinstance(data, dict):
        data = {}

    return {
        "session_id": data.get("session_id"),
        "result": data.get("result") if isinstance(data.get("result"), str) else "",
        "is_error": bool(data.get("is_error")) or not data,
        "num_turns": data.get("num_turns"),
    }


def parse_summary(result: str) -> tuple[str, str]:
    """要約からコミットのタイトルと本文を取り出す。"""

    match = _TITLE.search(result or "")
    title = match.group(1)[:72] if match else DEFAULT_TITLE
    body = (result[match.end():] if match else (result or "")).strip()
    return title, body


def claude_environment(paths: DevPaths, claude: Path) -> dict:
    """Claude Codeに渡す環境。APIキーやTelegram、GitHubのトークンは含めない。"""

    return {
        "PATH": f"{paths.venv / 'bin'}:{claude.parent}:{BASE_PATH}",
        "HOME": str(Path.home()),
        "LANG": os.environ.get("LANG", "ja_JP.UTF-8"),
        "TERM": "dumb",
    }


def git_environment() -> dict:
    """push とPR作成だけに使う環境。GitHubのトークンがあれば渡す。"""

    env = {"PATH": BASE_PATH, "HOME": str(Path.home()), "LANG": os.environ.get("LANG", "C.UTF-8")}

    # ops.env の GITHUB_TOKEN を優先する。なければMacのgh/gitの認証を使う
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    if token:
        env["GH_TOKEN"] = token

    return env


def find_claude():
    found = shutil.which("claude", path=f"{Path.home() / '.local/bin'}:{BASE_PATH}:{os.environ.get('PATH', '')}")
    return Path(found) if found else None


def run_claude_process(args, cwd, env, timeout, cancelled):
    """Claude Codeを実行する。取り消しや時間切れの時はプロセスごと止める。"""

    process = subprocess.Popen(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout

    while True:
        try:
            stdout, _ = process.communicate(timeout=POLL_SECONDS)
            return stdout
        except subprocess.TimeoutExpired:
            if cancelled() or time.monotonic() > deadline:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()

                if cancelled():
                    raise Cancelled()
                raise CommandError(f"Claude Codeが{timeout // 60}分以内に終わりませんでした")


class DevLoop:

    def __init__(self, paths: DevPaths, notify, claude=None, run=run_command,
                 run_claude=run_claude_process, python=sys.executable, clock=time.time):
        self.paths = paths
        self.notify = notify
        self.claude = claude
        self.run = run
        self.run_claude = run_claude
        self.python = python
        self.clock = clock

    # ── 状態 ──

    def _set_status(self, **fields):
        self.paths.status.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")

    def _cancelled(self) -> bool:
        return self.paths.cancel.exists()

    def _check_cancel(self):
        if self._cancelled():
            raise Cancelled()

    # ── 準備 ──

    def _git(self, *args, cwd=None, env=None, timeout=GIT_TIMEOUT_SECONDS):
        return self.run(["git", *args], timeout=timeout, cwd=str(cwd or self.paths.repo), env=env)

    def prepare_worktree(self, job_id: str) -> tuple[Path, str]:
        repo = self.paths.repo

        if not (repo / ".git").exists():
            repo.parent.mkdir(parents=True, exist_ok=True)
            self.run(["git", "clone", REMOTE_URL, str(repo)], timeout=GIT_TIMEOUT_SECONDS,
                     cwd=None, env=git_environment())

        self._git("fetch", "--prune", "origin", env=git_environment())
        self._git("worktree", "prune")
        branch = f"agent/{job_id}"
        worktree = self.paths.worktrees / job_id
        self.paths.worktrees.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "-b", branch, str(worktree), "origin/main")
        return worktree, branch

    def prepare_venv(self, worktree: Path):
        python = self.paths.venv / "bin" / "python"

        if not python.exists():
            self.run([self.python, "-m", "venv", str(self.paths.venv)], timeout=300, cwd=None, env=None)

        self.run(
            [str(python), "-m", "pip", "install", "-q", "-r", str(worktree / "requirements-dev.txt")],
            timeout=INSTALL_TIMEOUT_SECONDS, cwd=str(worktree), env=None,
        )

    def run_tests(self, worktree: Path) -> tuple[bool, str]:
        env = {"PATH": f"{self.paths.venv / 'bin'}:{BASE_PATH}", "HOME": str(Path.home()), "LANG": "C.UTF-8"}

        try:
            result = self.run(
                [str(self.paths.venv / "bin" / "python"), "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                timeout=TEST_TIMEOUT_SECONDS, cwd=str(worktree), env=env,
            )
        except CommandError as e:
            return False, str(e)

        return True, (result.stdout or "")[-TEST_TAIL_CHARS:]

    def changed(self, worktree: Path) -> bool:
        return bool(self._git("status", "--porcelain", cwd=worktree).stdout.strip())

    # ── Claude Code ──

    def ask_claude(self, worktree: Path, prompt: str, session_id=None) -> dict:
        args = [
            str(self.claude), "-p", prompt,
            "--output-format", "json",
            "--max-turns", str(MAX_TURNS),
            "--permission-mode", "acceptEdits",
            "--append-system-prompt", SYSTEM_PROMPT,
            "--allowedTools", *ALLOWED_TOOLS,
            "--disallowedTools", *DISALLOWED_TOOLS,
        ]

        if session_id:
            args += ["--resume", session_id]

        stdout = self.run_claude(
            args, str(worktree), claude_environment(self.paths, self.claude),
            ROUND_TIMEOUT_SECONDS, self._cancelled,
        )
        return parse_claude_output(stdout)

    # ── 仕上げ ──

    def publish(self, worktree: Path, branch: str, task: str, summary: str, passed: bool,
                rounds: int, test_tail: str) -> str:
        title, body = parse_summary(summary)
        self._git("add", "-A", cwd=worktree)
        message = f"{title}\n\n{body}\n\nDev loop: {branch}\n"
        self._git("commit", "-q", "-m", message, cwd=worktree)
        self._git("push", "-q", "-u", "origin", branch, cwd=worktree, env=git_environment())

        status = "全件成功" if passed else f"⚠️ {rounds}回直しても失敗（下書き）"
        pr_body = (
            f"## 依頼\n{task}\n\n## 変更内容\n{body or '（要約なし）'}\n\n"
            f"## テスト\n{status}\n\n```\n{test_tail[-1500:]}\n```\n\n"
            f"開発ループ（`ops/devloop.py`、Claude Code）で作成しました。マージ前に内容を確認してください。\n"
        )
        args = ["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title, "--body", pr_body]

        if not passed:
            args.append("--draft")

        result = self.run(args, timeout=120, cwd=str(worktree), env=git_environment())
        return (result.stdout or "").strip().splitlines()[-1] if result.stdout else branch

    def cleanup(self, worktree):
        if worktree is None:
            return

        try:
            self._git("worktree", "remove", "--force", str(worktree))
        except CommandError:
            shutil.rmtree(worktree, ignore_errors=True)

    # ── 1件 ──

    def run_job(self, request):
        job_id = request.get("id") if isinstance(request, dict) else None
        task = request.get("task") if isinstance(request, dict) else None

        if not (isinstance(job_id, str) and re.fullmatch(r"[0-9]{8}-[0-9]{4}-[0-9a-f]{4}", job_id)) or not valid_task(task):
            self.notify("⚠️ 開発依頼の形式が不正なため破棄しました。")
            return

        if self.claude is None:
            self.notify("⚠️ claude コマンドが見つかりません。Mac miniにClaude Codeを入れてください。")
            return

        started = self.clock()
        label = task.strip().splitlines()[0][:40]
        worktree = None
        self.paths.cancel.unlink(missing_ok=True)
        self._set_status(id=job_id, task=label, phase="準備", round=0, started=started)
        self.notify(f"🛠 開発を始めます: {label}\n/dev_status で進み具合、/dev_cancel で取り消し")

        try:
            worktree, branch = self.prepare_worktree(job_id)
            self.prepare_venv(worktree)
            self._check_cancel()

            prompt = build_prompt(task)
            session_id = None
            summary = ""
            passed, tail = False, ""
            rounds = 0

            for rounds in range(1, MAX_ROUNDS + 1):
                self._set_status(id=job_id, task=label, phase="実装", round=rounds, started=started)
                answer = self.ask_claude(worktree, prompt, session_id)
                self._check_cancel()

                if answer["is_error"] and not answer["result"]:
                    raise CommandError("Claude Codeが結果を返しませんでした（利用上限やログイン切れの可能性があります）")

                session_id = answer["session_id"] or session_id
                summary = answer["result"] or summary

                if not self.changed(worktree):
                    self.notify(f"ℹ️ 変更はありませんでした: {label}\n{system.redact(summary)[:1500]}")
                    return

                self._set_status(id=job_id, task=label, phase="テスト", round=rounds, started=started)
                passed, tail = self.run_tests(worktree)

                if passed or not session_id:
                    break

                prompt = retry_prompt(tail)

            self._check_cancel()
            self._set_status(id=job_id, task=label, phase="PR作成", round=rounds, started=started)
            url = self.publish(worktree, branch, task, summary, passed, rounds, tail)
            minutes = (self.clock() - started) / 60
            title, body = parse_summary(summary)
            head = "✅ PRを作りました" if passed else "⚠️ テストが通らないため下書きPRにしました"
            self.notify(
                f"{head}（{rounds}回、{minutes:.0f}分）\n{title}\n{url}\n\n{system.redact(body)[:1500]}\n\n"
                "CIの結果を確認してから「マージして」と指示してください。"
            )
        except Cancelled:
            self.notify(f"🚫 開発を取り消しました: {label}")
        except CommandError as e:
            self.notify(f"⚠️ 開発が止まりました: {label}\n{system.redact(str(e))[:1500]}")
        finally:
            self.cleanup(worktree)
            self.paths.status.unlink(missing_ok=True)
            self.paths.cancel.unlink(missing_ok=True)

    def process_queue(self):
        while True:
            pending = pending_requests(self.paths)

            if not pending:
                return

            path = pending[0]

            try:
                request = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                request = None

            path.unlink(missing_ok=True)

            try:
                self.run_job(request)
            except Exception as e:
                print("[DevLoop] 想定外のエラー:", type(e).__name__)
                self.notify(f"🚨 開発ループでエラーが発生しました: {type(e).__name__}。/logs devloop を確認してください。")


def main() -> int:
    from ops.runner import telegram_notify

    paths = default_paths()
    paths.queue.mkdir(parents=True, exist_ok=True)

    with paths.lock.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0

        DevLoop(paths, notify=telegram_notify, claude=find_claude()).process_queue()

    return 0


if __name__ == "__main__":
    sys.exit(main())
