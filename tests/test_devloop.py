"""開発ループのテスト。gitは本物（ローカルのbareリポジトリ）を使い、claude、pip、pytest、ghは偽物にする。"""
import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.process import CommandError, run_command
from ops import devloop
from ops.devloop import DevLoop, DevPaths


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def world(tmp_path):
    """origin（bare）と、それをクローンした ~/agent/dev を作る。"""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _git("init", "-q", "-b", "main", str(seed), cwd=tmp_path)
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        _git("config", key, value, cwd=seed)
    (seed / "requirements-dev.txt").write_text("pytest\n")
    (seed / "app.py").write_text("VALUE = 1\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "init", cwd=seed)
    _git("push", "-q", str(origin), "main", cwd=seed)

    paths = DevPaths(tmp_path / "agent")
    paths.state.mkdir(parents=True)
    _git("clone", "-q", str(origin), str(paths.repo), cwd=tmp_path)
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        _git("config", key, value, cwd=paths.repo)
    (paths.venv / "bin").mkdir(parents=True)
    (paths.venv / "bin" / "python").write_text("")
    return SimpleNamespace(origin=origin, paths=paths)


class Fakes:
    """git以外のコマンドとClaude Codeの偽物。"""

    def __init__(self, paths, answers, tests):
        self.paths = paths
        self.answers = list(answers)  # (編集する関数, 結果文, session_id)
        self.tests = list(tests)      # True/False
        self.commands = []
        self.claude_calls = []
        self.notes = []

    def run(self, args, timeout, cwd=None, env=None):
        self.commands.append(list(args))
        if args[0] == "git":
            return run_command(args, timeout=timeout, cwd=cwd, env=None)
        if args[0] == "gh":
            return SimpleNamespace(stdout="https://github.com/o/r/pull/99\n")
        if "pytest" in args:
            if self.tests.pop(0):
                return SimpleNamespace(stdout="5 passed in 0.1s\n")
            raise CommandError("python が失敗しました(終了コード1): FAILED tests/test_x.py::test_y")
        return SimpleNamespace(stdout="")

    def run_claude(self, args, cwd, env, timeout, cancelled):
        self.claude_calls.append(SimpleNamespace(args=args, cwd=cwd, env=env))
        edit, result, session = self.answers.pop(0)
        if edit:
            edit(Path(cwd))
        return json.dumps({"type": "result", "result": result, "session_id": session, "is_error": False})

    def loop(self, claude=Path("/opt/claude/bin/claude")):
        return DevLoop(self.paths, notify=self.notes.append, claude=claude,
                       run=self.run, run_claude=self.run_claude)


def _write(path, text):
    return lambda root: (root / path).write_text(text)


def _request(task="値を2にする"):
    return {"id": "20261225-1200-abcd", "task": task}


def _remote_file(origin, branch, name):
    return subprocess.run(["git", "--git-dir", str(origin), "show", f"{branch}:{name}"],
                          capture_output=True, text=True, check=True).stdout


# ── 1件の流れ ─────────────────────────────────────

def test_happy_path_commits_pushes_and_opens_pr(world):
    fakes = Fakes(world.paths, [(_write("app.py", "VALUE = 2\n"),
                                 "TITLE: feat: set value to 2\n値を2にしました。", "s1")], [True])

    fakes.loop().run_job(_request())

    assert _remote_file(world.origin, "agent/20261225-1200-abcd", "app.py") == "VALUE = 2\n"
    gh = next(c for c in fakes.commands if c[0] == "gh")
    assert gh[gh.index("--title") + 1] == "feat: set value to 2"
    assert "--draft" not in gh
    assert "値を2にする" in gh[gh.index("--body") + 1]
    assert fakes.notes[-1].startswith("✅ PRを作りました")
    assert "https://github.com/o/r/pull/99" in fakes.notes[-1]
    # 後始末: worktreeと状態ファイルが残らない
    assert not (world.paths.worktrees / "20261225-1200-abcd").exists()
    assert not world.paths.status.exists()


def test_main_is_not_changed(world):
    fakes = Fakes(world.paths, [(_write("app.py", "VALUE = 2\n"), "TITLE: feat: x\n本文", "s1")], [True])
    fakes.loop().run_job(_request())
    assert _remote_file(world.origin, "main", "app.py") == "VALUE = 1\n"


def test_failed_tests_are_sent_back_in_same_session(world):
    fakes = Fakes(world.paths, [
        (_write("app.py", "VALUE = 'x'\n"), "TITLE: feat: first\n1回目", "s1"),
        (_write("app.py", "VALUE = 2\n"), "TITLE: feat: fixed\n直しました", "s1"),
    ], [False, True])

    fakes.loop().run_job(_request())

    second = fakes.claude_calls[1].args
    assert second[second.index("--resume") + 1] == "s1"
    assert "FAILED tests/test_x.py::test_y" in second[second.index("-p") + 1]
    gh = next(c for c in fakes.commands if c[0] == "gh")
    assert gh[gh.index("--title") + 1] == "feat: fixed"
    assert "（2回" in fakes.notes[-1]


def test_still_failing_after_max_rounds_becomes_draft(world):
    answers = [(_write("app.py", f"VALUE = {i + 10}\n"), "TITLE: feat: try\nだめでした", "s1")
               for i in range(devloop.MAX_ROUNDS)]
    fakes = Fakes(world.paths, answers, [False] * devloop.MAX_ROUNDS)

    fakes.loop().run_job(_request())

    assert len(fakes.claude_calls) == devloop.MAX_ROUNDS
    gh = next(c for c in fakes.commands if c[0] == "gh")
    assert "--draft" in gh
    assert fakes.notes[-1].startswith("⚠️ テストが通らないため下書きPR")


def test_no_changes_opens_no_pr(world):
    fakes = Fakes(world.paths, [(None, "TITLE: chore: nothing\nすでに対応済みでした", "s1")], [])

    fakes.loop().run_job(_request())

    assert not any(c[0] == "gh" for c in fakes.commands)
    assert fakes.notes[-1].startswith("ℹ️ 変更はありませんでした")


def test_claude_without_result_stops_the_job(world):
    fakes = Fakes(world.paths, [], [])
    fakes.run_claude = lambda *a: ""  # 利用上限などで何も返らない
    fakes.loop().run_job(_request())
    assert fakes.notes[-1].startswith("⚠️ 開発が止まりました")
    assert not (world.paths.worktrees / "20261225-1200-abcd").exists()


def test_cancel_during_claude_stops_without_pr(world):
    fakes = Fakes(world.paths, [], [])

    def cancelled_run(args, cwd, env, timeout, cancelled):
        world.paths.cancel.touch()
        assert cancelled()
        raise devloop.Cancelled()

    fakes.run_claude = cancelled_run
    fakes.loop().run_job(_request())

    assert not any(c[0] == "gh" for c in fakes.commands)
    assert fakes.notes[-1].startswith("🚫 開発を取り消しました")
    assert not world.paths.cancel.exists()


def test_missing_claude_is_reported(world):
    fakes = Fakes(world.paths, [], [])
    fakes.loop(claude=None).run_job(_request())
    assert "claude コマンドが見つかりません" in fakes.notes[-1]
    assert fakes.commands == []


@pytest.mark.parametrize("request_data", [
    None, {"id": "../../x", "task": "a"}, {"id": "20261225-1200-abcd", "task": ""},
    {"id": "20261225-1200-abcd", "task": "あ" * (devloop.MAX_TASK_LENGTH + 1)},
])
def test_invalid_requests_are_dropped(world, request_data):
    fakes = Fakes(world.paths, [], [])
    fakes.loop().run_job(request_data)
    assert fakes.commands == []
    assert "不正" in fakes.notes[-1]


# ── Claude Codeへ渡すもの ──────────────────────────

def test_claude_gets_limited_tools_and_no_secrets(world, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    fakes = Fakes(world.paths, [(_write("app.py", "VALUE = 2\n"), "TITLE: feat: x\n本文", "s1")], [True])

    fakes.loop().run_job(_request())

    call = fakes.claude_calls[0]
    assert set(call.env) == {"PATH", "HOME", "LANG", "TERM"}
    assert "secret" not in json.dumps(call.env)
    assert call.env["PATH"].startswith(str(world.paths.venv / "bin"))
    args = call.args
    assert args[args.index("--permission-mode") + 1] == "acceptEdits"
    allowed = args[args.index("--allowedTools") + 1:args.index("--disallowedTools")]
    assert "Bash(git push *)" not in allowed and not any(a.startswith("Bash(gh") for a in allowed)
    assert "Bash(git push *)" in args[args.index("--disallowedTools") + 1:]
    assert call.cwd == str(world.paths.worktrees / "20261225-1200-abcd")


def test_push_uses_github_token_but_tests_do_not(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert devloop.git_environment()["GH_TOKEN"] == "ghp_x"
    paths = DevPaths(Path("/r"))
    assert "GH_TOKEN" not in devloop.claude_environment(paths, Path("/c/claude"))


# ── 解析 ───────────────────────────────────────

def test_parse_output_and_summary():
    out = devloop.parse_claude_output('{"result": "TITLE: fix: a\\n本文1\\n本文2", "session_id": "s", "is_error": false}')
    assert out["session_id"] == "s" and not out["is_error"]
    assert devloop.parse_summary(out["result"]) == ("fix: a", "本文1\n本文2")


def test_parse_handles_garbage():
    assert devloop.parse_claude_output("not json")["is_error"]
    assert devloop.parse_summary("タイトルなし")[0] == devloop.DEFAULT_TITLE


# ── キューと取り消し ───────────────────────────────

def test_enqueue_and_process_in_order(tmp_path):
    paths = DevPaths(tmp_path)
    paths.state.mkdir()
    devloop.enqueue(paths, "一つ目")
    devloop.enqueue(paths, "二つ目")
    seen = []
    loop = DevLoop(paths, notify=lambda t: None, claude=Path("/c"))
    loop.run_job = lambda request: seen.append(request["task"])

    loop.process_queue()

    assert seen == ["一つ目", "二つ目"]
    assert devloop.pending_requests(paths) == []


def test_enqueue_rejects_empty(tmp_path):
    with pytest.raises(ValueError):
        devloop.enqueue(DevPaths(tmp_path), "  ")


def test_request_cancel_clears_queue_and_marks_running(tmp_path):
    paths = DevPaths(tmp_path)
    paths.state.mkdir()
    devloop.enqueue(paths, "a")
    paths.status.write_text(json.dumps({"task": "実行中"}))

    assert devloop.request_cancel(paths) == 1
    assert paths.cancel.exists()


def test_cancel_kills_running_process(tmp_path):
    marker = tmp_path / "cancel"
    script = "import time; time.sleep(60)"

    def cancelled():
        return marker.exists()

    marker.touch()
    with pytest.raises(devloop.Cancelled):
        devloop.run_claude_process(["python3", "-c", script], str(tmp_path), None, 60, cancelled)


# ── Ops Bot ───────────────────────────────────────

def test_dev_task_text_keeps_newlines():
    assert __import__("ops.bot").bot.dev_task_text("/dev 一行目\n二行目") == "一行目\n二行目"
    assert __import__("ops.bot").bot.dev_task_text("/dev\n改行から") == "改行から"
    assert __import__("ops.bot").bot.dev_task_text("/dev") == ""


def _update(text):
    return SimpleNamespace(message=SimpleNamespace(text=text, reply_text=AsyncMock()))


def test_dev_command_enqueues(tmp_path, monkeypatch):
    from ops import bot
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    update = _update("/dev /stats に件数を出す")

    asyncio.run(bot.request_dev(update, None))

    pending = devloop.pending_requests(devloop.default_paths())
    assert len(pending) == 1
    assert json.loads(pending[0].read_text())["task"] == "/stats に件数を出す"
    assert "受け付けました" in update.message.reply_text.call_args.args[0]


def test_dev_command_without_task_shows_usage(tmp_path, monkeypatch):
    from ops import bot
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path / "state"))
    update = _update("/dev")
    asyncio.run(bot.request_dev(update, None))
    assert update.message.reply_text.call_args.args[0].startswith("使い方")


def test_dev_status_and_cancel(tmp_path, monkeypatch):
    from ops import bot
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    paths = devloop.default_paths()
    paths.status.write_text(json.dumps({"task": "値を2に", "phase": "テスト", "round": 1, "started": 0}))
    devloop.enqueue(paths, "次の依頼")

    update = _update("/dev_status")
    asyncio.run(bot.show_dev_status(update, None))
    text = update.message.reply_text.call_args.args[0]
    assert "値を2に" in text and "テスト" in text and "待機中: 1件" in text

    update = _update("/dev_cancel")
    asyncio.run(bot.cancel_dev(update, None))
    assert paths.cancel.exists()
    assert devloop.pending_requests(paths) == []


# ── launchd ──────────────────────────────────────

def test_devloop_plist_watches_its_own_queue(tmp_path):
    import plistlib
    from ops import install
    data = plistlib.loads(install.render_plist("devloop", tmp_path / "ops", tmp_path / "agent"))
    assert data["Label"] == "com.agent.devloop"
    assert data["ProgramArguments"][-2:] == ["-m", "ops.devloop"]
    assert data["QueueDirectories"] == [str(tmp_path / "agent" / "state" / "dev-requests")]
    assert data["EnvironmentVariables"]["AGENT_ENV_FILE"].endswith("ops.env")
    assert ".local/bin" in data["EnvironmentVariables"]["PATH"]
    assert "KeepAlive" not in data
