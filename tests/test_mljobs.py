"""機械学習の実験の実行と監視のテスト。実験は小さなPythonのプロセスで本当に動かす。"""
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ops import mljobs
from ops.mljobs import ConfigError, JobPaths, JobRunner


def _config(paths, body):
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.config.write_text(body, encoding="utf-8")


def _experiment_toml(name, cwd, script, extra=""):
    command = json.dumps([sys.executable, "-c", script])
    return f"""
[experiments.{name}]
cwd = "{cwd}"
command = {command}
metrics = {{ loss = 'loss=([0-9.]+)', acc = 'acc=([0-9.]+)' }}
{extra}
"""


@pytest.fixture
def paths(tmp_path):
    p = JobPaths(tmp_path / "agent")
    p.state.mkdir(parents=True)
    return p


def _runner(paths, **kwargs):
    notes = []
    runner = JobRunner(paths, notify=notes.append, sleep=lambda s: time.sleep(0.02), **kwargs)
    return runner, notes


# ── 設定 ──────────────────────────────────────

def test_missing_config_means_no_experiments(paths):
    assert mljobs.load_experiments(paths.config) == {}


def test_config_is_parsed(paths, tmp_path):
    _config(paths, _experiment_toml("mnist", tmp_path, "print(1)", "timeout_minutes = 30\nenv = { SEED = \"1\" }"))
    experiment = mljobs.load_experiments(paths.config)["mnist"]
    assert experiment.command[0] == sys.executable
    assert experiment.timeout_minutes == 30
    assert experiment.notify_every_minutes == mljobs.DEFAULT_NOTIFY_MINUTES
    assert experiment.env == {"SEED": "1"}
    assert set(experiment.metrics) == {"loss", "acc"}


def test_cwd_expands_home(paths, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    _config(paths, '[experiments.a]\ncwd = "~/ml"\ncommand = ["python", "t.py"]\n')
    assert mljobs.load_experiments(paths.config)["a"].cwd == tmp_path / "ml"


@pytest.mark.parametrize("body, message", [
    ('[experiments."bad name"]\ncwd = "/x"\ncommand = ["a"]', "実験名"),
    ('[experiments.a]\ncwd = "/x"\ncommand = "python train.py"', "文字列のリスト"),
    ('[experiments.a]\ncwd = "rel"\ncommand = ["a"]', "絶対パス"),
    ('[experiments.a]\ncwd = "/x"\ncommand = ["a"]\ntimeout_minutes = 0', "timeout_minutes"),
    ('[experiments.a]\ncwd = "/x"\ncommand = ["a"]\nmetrics = { loss = "loss" }', "( )"),
    ('[experiments.a]\ncwd = "/x"\ncommand = ["a"]\nmetrics = { loss = "(" }', "正規表現"),
    ("これはTOMLではない = = =", "読めません"),
])
def test_invalid_config_is_rejected(paths, body, message):
    _config(paths, body)
    with pytest.raises(ConfigError, match=message.replace("(", r"\(").replace(")", r"\)")):
        mljobs.load_experiments(paths.config)


# ── 実行 ──────────────────────────────────────

SCRIPT_OK = "import sys\nfor i in range(3):\n    print(f'epoch {i} loss=0.{9-i} acc=0.{5+i}')\n"


def test_successful_run_reports_last_metrics(paths, tmp_path):
    _config(paths, _experiment_toml("mnist", tmp_path, SCRIPT_OK))
    runner, notes = _runner(paths)

    runner.run("mnist")

    assert notes[0].startswith("🧪 実験を始めました: mnist")
    assert notes[-1].startswith("✅ 実験が終わりました: mnist")
    assert "loss=0.7" in notes[-1] and "acc=0.7" in notes[-1]
    assert "epoch 2" in mljobs.log_path(paths, "mnist").read_text()
    assert not paths.status.exists()


def test_failed_run_shows_exit_code_and_tail(paths, tmp_path):
    _config(paths, _experiment_toml("bad", tmp_path, "print('loss=1.5')\nraise SystemExit(3)"))
    runner, notes = _runner(paths)

    runner.run("bad")

    assert "終了コード 3" in notes[-1]
    assert "loss=1.5" in notes[-1]


def test_secrets_in_log_are_redacted(paths, tmp_path):
    _config(paths, _experiment_toml("leak", tmp_path, "print('token 123456789:ABCdefGHIjklMNOpqrSTUvwxYZ0123456789')\nraise SystemExit(1)"))
    runner, notes = _runner(paths)
    runner.run("leak")
    assert "ABCdefGHIjklMNOpqrSTUvwxYZ0123456789" not in notes[-1]


def test_environment_has_no_tokens(paths, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-token")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-gh")
    script = "import os\nprint('keys=' + ','.join(sorted(os.environ)))\nprint('seed=' + os.environ.get('SEED', ''))"
    _config(paths, _experiment_toml("env", tmp_path, script, 'env = { SEED = "7" }'))
    runner, _ = _runner(paths)

    runner.run("env")

    log = mljobs.log_path(paths, "env").read_text()
    assert "TELEGRAM_BOT_TOKEN" not in log and "GITHUB_TOKEN" not in log
    assert "seed=7" in log


def test_cancel_stops_running_process(paths, tmp_path):
    _config(paths, _experiment_toml("long", tmp_path, "import time\nprint('loss=0.5', flush=True)\ntime.sleep(60)"))
    runner, notes = _runner(paths)
    started = time.monotonic()

    original = runner.sleep

    def sleep_then_cancel(seconds):
        paths.cancel.touch()
        original(seconds)

    runner.sleep = sleep_then_cancel
    runner.run("long")

    assert time.monotonic() - started < 30
    assert notes[-1].startswith("🚫 実験を中止しました: long")
    assert not paths.cancel.exists()


def test_timeout_stops_process(paths, tmp_path):
    _config(paths, _experiment_toml("slow", tmp_path, "import time\ntime.sleep(60)", "timeout_minutes = 1"))
    now = [0.0]

    def clock():
        now[0] += 20  # 呼ぶたびに20秒進む
        return now[0]

    runner, notes = _runner(paths, clock=clock)
    runner.run("slow")
    assert notes[-1].startswith("⏱ 実験を時間切れで止めました: slow")


def test_progress_notices(paths, tmp_path):
    script = "import time\nfor i in range(4):\n    print(f'loss=0.{9-i}', flush=True)\n    time.sleep(0.15)"
    _config(paths, _experiment_toml("prog", tmp_path, script, "notify_every_minutes = 1"))
    now = [0.0]

    def clock():
        now[0] += 30
        return now[0]

    runner, notes = _runner(paths, clock=clock)
    runner.run("prog")
    progress = [n for n in notes if "実行中" in n]
    assert progress and "loss=" in progress[0]


def test_unknown_and_missing_cwd(paths, tmp_path):
    _config(paths, _experiment_toml("gone", tmp_path / "nope", "print(1)"))
    runner, notes = _runner(paths)
    runner.run("other")
    runner.run("gone")
    assert "登録されていません" in notes[0]
    assert "作業フォルダがありません" in notes[1]


def test_queue_runs_in_order_and_drops_bad_requests(paths, tmp_path):
    _config(paths, _experiment_toml("a", tmp_path, "print('loss=1')") + _experiment_toml("b", tmp_path, "print('loss=2')"))
    mljobs.enqueue(paths, "a")
    (paths.queue / "0-bad.json").write_text(json.dumps({"name": "../x"}))
    mljobs.enqueue(paths, "b")
    runner, notes = _runner(paths)

    runner.process_queue()

    done = [n for n in notes if n.startswith("✅")]
    assert [n.split(": ")[1].split("（")[0] for n in done] == ["a", "b"]
    assert any("不正" in n for n in notes)
    assert mljobs.pending_requests(paths) == []


def test_tail_keeps_last_carriage_return_segment(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("start\n 10%|#  \r 50%|#####  \r100%|##########\nloss=0.1\n")
    assert mljobs.tail(log).splitlines() == ["start", "100%|##########", "loss=0.1"]


# ── Ops Bot ───────────────────────────────────

def _update():
    return SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))


@pytest.fixture
def bot_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path / "agent" / "state"))
    paths = mljobs.default_paths()
    paths.state.mkdir(parents=True)
    _config(paths, _experiment_toml("mnist", tmp_path, SCRIPT_OK))
    from ops import bot
    return SimpleNamespace(bot=bot, paths=paths)


def _reply(update):
    return update.message.reply_text.call_args.args[0]


def test_jobs_lists_registered(bot_env):
    update = _update()
    asyncio.run(bot_env.bot.list_jobs(update, None))
    assert "mnist" in _reply(update)


def test_job_run_enqueues_only_registered(bot_env):
    update = _update()
    asyncio.run(bot_env.bot.run_job(update, SimpleNamespace(args=["mnist"])))
    assert "受け付けました" in _reply(update)
    assert len(mljobs.pending_requests(bot_env.paths)) == 1

    update = _update()
    asyncio.run(bot_env.bot.run_job(update, SimpleNamespace(args=["rm -rf /"])))
    assert _reply(update).startswith("使い方")
    assert len(mljobs.pending_requests(bot_env.paths)) == 1


def test_job_status_and_stop(bot_env):
    paths = bot_env.paths
    paths.logs.mkdir(parents=True)
    mljobs.log_path(paths, "mnist").write_text("epoch 1 loss=0.42 acc=0.8\n")
    paths.status.write_text(json.dumps({"name": "mnist", "started": time.time() - 120}))

    update = _update()
    asyncio.run(bot_env.bot.show_job_status(update, None))
    assert "loss=0.42" in _reply(update) and "2分" in _reply(update)

    update = _update()
    asyncio.run(bot_env.bot.stop_job(update, None))
    assert paths.cancel.exists()


def test_bad_config_is_reported(bot_env):
    bot_env.paths.config.write_text("= =")
    update = _update()
    asyncio.run(bot_env.bot.list_jobs(update, None))
    assert "設定に誤り" in _reply(update)


def test_plist_watches_ml_queue(tmp_path):
    import plistlib
    from ops import install
    data = plistlib.loads(install.render_plist("mljob", tmp_path / "ops", tmp_path / "agent"))
    assert data["Label"] == "com.agent.mljob"
    assert data["ProgramArguments"][-2:] == ["-m", "ops.mljobs"]
    assert data["QueueDirectories"] == [str(tmp_path / "agent" / "state" / "ml-requests")]
