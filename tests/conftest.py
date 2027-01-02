"""テストを実行環境から切り離す。常駐サービスの設定などを読まないようにする。"""
import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.delenv("AGENT_STATE_DIR", raising=False)
    monkeypatch.delenv("AGENT_ENV_FILE", raising=False)


@pytest.fixture(autouse=True)
def fresh_store(monkeypatch):
    """テストごとに空の保存先を使う。"""
    import main
    from store import Store, StoredApprovals

    fresh = Store()
    monkeypatch.setattr(main, "store", fresh)
    monkeypatch.setattr(main, "approvals", StoredApprovals(fresh))
    return fresh


@pytest.fixture(autouse=True)
def fresh_assistant(tmp_path_factory, monkeypatch):
    """テストごとに空のアシスタント用データベースを使い、送信先や時計を初期状態に戻す。"""
    from assistant.db import Database
    from assistant.runtime import RT

    for name in ("db", "bot", "planner", "helper", "calendar", "owner", "allowed", "clock"):
        monkeypatch.setattr(RT, name, getattr(RT, name))
    RT.db = Database(tmp_path_factory.mktemp("assistant") / "assistant.db")
    RT.bot = None
    RT.helper = None
    return RT
