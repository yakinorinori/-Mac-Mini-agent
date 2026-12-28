"""登録済みの機械学習の実験を実行し、ログを見て進み具合と結果をTelegramへ知らせる（Phase 6）。

Ops Botの /job_run 名前 で受け、launchdが state/ml-requests に依頼が置かれた時に起動する。
1件ずつ処理して終了する。デプロイのrunnerや開発ループとは別に動く。

実行できるのは ~/agent/experiments.toml に登録した実験だけ。Telegramからは名前を選ぶだけで、
コマンドや引数は送れない。設定はMac miniで利用者が書く。

    [experiments.mnist]
    cwd = "~/ml/mnist"
    command = ["python", "train.py", "--epochs", "5"]
    timeout_minutes = 120          # 省略時 240
    notify_every_minutes = 15      # 省略時 30。0で途中経過なし
    metrics = { loss = 'loss[=:]\\s*([0-9.]+)', acc = 'acc(?:uracy)?[=:]\\s*([0-9.]+)' }
    env = { PYTHONUNBUFFERED = "1" }

    python -m ops.mljobs --check    # 設定の確認
"""
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ops import system

DEFAULT_TIMEOUT_MINUTES = 240
MAX_TIMEOUT_MINUTES = 24 * 60
DEFAULT_NOTIFY_MINUTES = 30
POLL_SECONDS = 5
TAIL_LINES = 15
MAX_LOG_BYTES = 200 * 1024 * 1024  # これを超えたら書き込みを止める（ディスクを守る）
BASE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class ConfigError(Exception):
    pass


@dataclass
class Experiment:
    name: str
    cwd: Path
    command: list
    timeout_minutes: int = DEFAULT_TIMEOUT_MINUTES
    notify_every_minutes: int = DEFAULT_NOTIFY_MINUTES
    metrics: dict = field(default_factory=dict)  # 名前 -> コンパイル済みの正規表現
    env: dict = field(default_factory=dict)


@dataclass
class JobPaths:
    root: Path

    @property
    def state(self): return self.root / "state"
    @property
    def queue(self): return self.state / "ml-requests"
    @property
    def status(self): return self.state / "mljob.json"
    @property
    def cancel(self): return self.state / "mljob.cancel"
    @property
    def lock(self): return self.state / "mljob.lock"
    @property
    def logs(self): return self.state / "logs" / "ml"
    @property
    def config(self): return self.root / "experiments.toml"


def default_paths() -> JobPaths:
    return JobPaths(system.state_dir().parent)


# ── 設定 ──────────────────────────────────────

def _int(value, name, field_name, low, high, default):
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ConfigError(f"{name}: {field_name} は{low}〜{high}の整数にしてください")
    return value


def load_experiments(path: Path) -> dict:
    """設定を読み、検証する。設定がなければ空。"""

    if not path.is_file():
        return {}

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"experiments.toml を読めません: {e}")

    experiments = {}

    for name, raw in (data.get("experiments") or {}).items():
        if not _NAME.match(name):
            raise ConfigError(f"実験名 {name!r} は英数字、_、- の40文字以内にしてください")
        if not isinstance(raw, dict):
            raise ConfigError(f"{name}: 設定が表になっていません")

        command = raw.get("command")
        if not (isinstance(command, list) and command and all(isinstance(a, str) and a for a in command)):
            raise ConfigError(f"{name}: command は文字列のリストにしてください（シェルは使いません）")

        cwd = Path(os.path.expanduser(str(raw.get("cwd", "")))) if raw.get("cwd") else None
        if cwd is None or not cwd.is_absolute():
            raise ConfigError(f"{name}: cwd は絶対パス（~/ 可）にしてください")

        metrics = {}
        for metric, pattern in (raw.get("metrics") or {}).items():
            try:
                compiled = re.compile(str(pattern))
            except re.error as e:
                raise ConfigError(f"{name}: metrics.{metric} の正規表現が不正です: {e}")
            if compiled.groups < 1:
                raise ConfigError(f"{name}: metrics.{metric} には値を取り出す ( ) を1つ入れてください")
            metrics[str(metric)] = compiled

        env = raw.get("env") or {}
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ConfigError(f"{name}: env は文字列どうしにしてください")

        experiments[name] = Experiment(
            name=name, cwd=cwd, command=list(command),
            timeout_minutes=_int(raw.get("timeout_minutes"), name, "timeout_minutes", 1, MAX_TIMEOUT_MINUTES,
                                 DEFAULT_TIMEOUT_MINUTES),
            notify_every_minutes=_int(raw.get("notify_every_minutes"), name, "notify_every_minutes", 0, 24 * 60,
                                      DEFAULT_NOTIFY_MINUTES),
            metrics=metrics, env=dict(env),
        )

    return experiments


# ── キュー ─────────────────────────────────────

def enqueue(paths: JobPaths, name: str) -> None:
    paths.queue.mkdir(parents=True, exist_ok=True)
    temporary = paths.state / f".ml-{time.time_ns()}.tmp"
    temporary.write_text(json.dumps({"name": name}), encoding="utf-8")
    os.replace(temporary, paths.queue / f"{time.time_ns()}-{name}.json")


def pending_requests(paths: JobPaths) -> list:
    return sorted(p for p in paths.queue.glob("*.json") if p.is_file()) if paths.queue.exists() else []


def read_status(paths: JobPaths):
    try:
        return json.loads(paths.status.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def request_cancel(paths: JobPaths) -> int:
    removed = 0
    for path in pending_requests(paths):
        path.unlink(missing_ok=True)
        removed += 1
    if read_status(paths):
        paths.cancel.touch()
    return removed


def log_path(paths: JobPaths, name: str) -> Path:
    return paths.logs / f"{name}.log"


def tail(path: Path, lines=TAIL_LINES) -> str:
    """ログの最後の行を返す（大きいファイルでも末尾だけ読む）。"""

    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 64 * 1024))
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""

    # tqdm などの \r による上書きは最後の表示だけ残す
    # splitlines は \r でも区切るので、\n だけで区切ってから最後の上書きを取る
    rows = [row.rstrip("\r").rsplit("\r", 1)[-1] for row in data.split("\n")]
    rows = rows[:-1] if rows and rows[-1] == "" else rows
    return "\n".join(rows[-lines:])


def latest_metrics(experiment: Experiment, text: str) -> dict:
    """各指標の最後に見つかった値を返す。"""

    found = {}
    for metric, pattern in experiment.metrics.items():
        matches = pattern.findall(text)
        if matches:
            last = matches[-1]
            found[metric] = last[0] if isinstance(last, tuple) else last
    return found


def format_metrics(metrics: dict) -> str:
    return "、".join(f"{k}={v}" for k, v in metrics.items()) if metrics else "（指標なし）"


def minutes_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}時間{minutes % 60}分" if minutes >= 60 else f"{minutes}分"


# ── 実行 ──────────────────────────────────────

def job_environment(experiment: Experiment) -> dict:
    """実験に渡す環境。Telegram、GitHub、APIのトークンは含めない。"""

    env = {
        "PATH": BASE_PATH, "HOME": str(Path.home()), "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONUNBUFFERED": "1",
    }
    env.update(experiment.env)
    return env


class JobRunner:

    def __init__(self, paths: JobPaths, notify, clock=time.monotonic, wall=time.time, popen=subprocess.Popen,
                 sleep=time.sleep):
        self.paths = paths
        self.notify = notify
        self.clock = clock
        self.wall = wall
        self.popen = popen
        self.sleep = sleep

    def _status(self, **fields):
        self.paths.status.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")

    def _stop(self, process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        for _ in range(30):
            if process.poll() is not None:
                return
            self.sleep(1)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()

    def run(self, name: str):
        try:
            experiments = load_experiments(self.paths.config)
        except ConfigError as e:
            self.notify(f"⚠️ 実験の設定に誤りがあります: {e}")
            return

        experiment = experiments.get(name)
        if experiment is None:
            self.notify(f"⚠️ 実験 {name} は登録されていません。/jobs で一覧を確認してください。")
            return
        if not experiment.cwd.is_dir():
            self.notify(f"⚠️ 実験 {name} の作業フォルダがありません: {experiment.cwd}")
            return

        self.paths.logs.mkdir(parents=True, exist_ok=True)
        log = log_path(self.paths, name)
        self.paths.cancel.unlink(missing_ok=True)
        started, started_wall = self.clock(), self.wall()
        self._status(name=name, started=started_wall, pid=None)

        try:
            with log.open("wb") as output:
                process = self.popen(
                    experiment.command, cwd=str(experiment.cwd), env=job_environment(experiment),
                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
                )
                self._status(name=name, started=started_wall, pid=process.pid)
                self.notify(
                    f"🧪 実験を始めました: {name}\n"
                    f"上限 {minutes_text(experiment.timeout_minutes * 60)}。/job_status で状況、/job_stop で中止"
                )
                outcome = self._watch(experiment, process, log, started)
        except OSError as e:
            self.notify(f"⚠️ 実験 {name} を起動できませんでした: {type(e).__name__}: {e}")
            outcome = None
        finally:
            self.paths.status.unlink(missing_ok=True)
            self.paths.cancel.unlink(missing_ok=True)

        if outcome is not None:
            self._report(experiment, log, started, *outcome)

    def _watch(self, experiment, process, log, started):
        """終わるまで待つ。(理由, 終了コード) を返す。"""

        next_notice = started + experiment.notify_every_minutes * 60 if experiment.notify_every_minutes else None
        deadline = started + experiment.timeout_minutes * 60

        while True:
            code = process.poll()
            if code is not None:
                return "finished", code

            now = self.clock()

            if self.paths.cancel.exists():
                self._stop(process)
                return "cancelled", process.poll()
            if now > deadline:
                self._stop(process)
                return "timeout", process.poll()
            if log.exists() and log.stat().st_size > MAX_LOG_BYTES:
                self._stop(process)
                return "log_too_large", process.poll()

            if next_notice is not None and now >= next_notice:
                metrics = latest_metrics(experiment, tail(log, 200))
                self.notify(f"🧪 {experiment.name} 実行中（{minutes_text(now - started)}）: {format_metrics(metrics)}")
                next_notice = now + experiment.notify_every_minutes * 60

            self.sleep(POLL_SECONDS)

    def _report(self, experiment, log, started, reason, code):
        elapsed = minutes_text(self.clock() - started)
        text = tail(log, 400)
        metrics = format_metrics(latest_metrics(experiment, text))
        last = system.redact(tail(log))

        if reason == "finished" and code == 0:
            self.notify(f"✅ 実験が終わりました: {experiment.name}（{elapsed}）\n{metrics}")
            return

        head = {
            "finished": f"⚠️ 実験が失敗しました: {experiment.name}（終了コード {code}、{elapsed}）",
            "cancelled": f"🚫 実験を中止しました: {experiment.name}（{elapsed}）",
            "timeout": f"⏱ 実験を時間切れで止めました: {experiment.name}（{elapsed}）",
            "log_too_large": f"⚠️ ログが大きすぎるため実験を止めました: {experiment.name}（{elapsed}）",
        }[reason]
        self.notify(f"{head}\n{metrics}\n\n最後のログ:\n{last[-1500:]}")

    def process_queue(self):
        while True:
            pending = pending_requests(self.paths)
            if not pending:
                return
            path = pending[0]
            try:
                name = json.loads(path.read_text(encoding="utf-8")).get("name")
            except (OSError, ValueError, AttributeError):
                name = None
            path.unlink(missing_ok=True)

            if not (isinstance(name, str) and _NAME.match(name)):
                self.notify("⚠️ 実験の依頼の形式が不正なため破棄しました。")
                continue

            try:
                self.run(name)
            except Exception as e:
                print("[MLJob] 想定外のエラー:", type(e).__name__)
                self.notify(f"🚨 実験の実行でエラーが発生しました: {type(e).__name__}。/logs mljob を確認してください。")


def check(paths: JobPaths) -> int:
    try:
        experiments = load_experiments(paths.config)
    except ConfigError as e:
        print(f"設定エラー: {e}")
        return 1
    if not experiments:
        print(f"登録された実験はありません: {paths.config}")
        return 0
    for experiment in experiments.values():
        mark = "OK" if experiment.cwd.is_dir() else "作業フォルダなし"
        print(f"{experiment.name}: {' '.join(experiment.command)}（{experiment.cwd}、{mark}）")
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    paths = default_paths()

    if argv[:1] == ["--check"]:
        return check(paths)

    from ops.runner import telegram_notify

    paths.queue.mkdir(parents=True, exist_ok=True)
    with paths.lock.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        JobRunner(paths, notify=telegram_notify).process_queue()
    return 0


if __name__ == "__main__":
    sys.exit(main())
