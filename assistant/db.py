"""アシスタント機能のデータ（タスクなど）。state/assistant.db（権限600）に保存する。

agent.db（承認待ちや実行ログ）とは別のファイルにして、機能を足しても本番の記録に影響しないようにする。
"""
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    due TEXT,
    priority INTEGER NOT NULL DEFAULT 2,
    minutes INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    created REAL NOT NULL,
    done_at REAL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks (status, due);
"""

OPEN, DONE, DELETED = "open", "done", "deleted"


class Database:

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))

        os.chmod(path, 0o600)
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self.ensure(SCHEMA)

    def ensure(self, script: str):
        """機能ごとの表を作る（なければ）。"""
        with self._lock:
            self._conn.executescript(script)

    def execute(self, sql, params=()):
        with self._lock:
            return self._conn.execute(sql, params)

    def rows(self, sql, params=()) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, params).fetchall()]

    # ── 設定など ──

    def get(self, key, default=None):
        rows = self.rows("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key, value):
        self.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, str(value)))

    def delete(self, key):
        self.execute("DELETE FROM kv WHERE key = ?", (key,))

    # ── タスク ──

    def add_task(self, title, due=None, priority=2, minutes=None) -> int:
        cursor = self.execute(
            "INSERT INTO tasks (title, due, priority, minutes, created) VALUES (?, ?, ?, ?, ?)",
            (title, due.isoformat() if due else None, priority, minutes, time.time()),
        )
        return cursor.lastrowid

    def task(self, task_id):
        rows = self.rows("SELECT * FROM tasks WHERE id = ?", (task_id,))
        return rows[0] if rows else None

    def open_tasks(self) -> list[dict]:
        # 期限のあるものを先に、期限が近い順、同じなら優先度の高い順
        return self.rows(
            "SELECT * FROM tasks WHERE status = ? ORDER BY due IS NULL, due, priority, id", (OPEN,)
        )

    def set_status(self, task_id, status) -> bool:
        done_at = time.time() if status == DONE else None
        cursor = self.execute("UPDATE tasks SET status = ?, done_at = ? WHERE id = ? AND status = ?",
                              (status, done_at, task_id, OPEN if status != OPEN else DONE))
        return cursor.rowcount == 1

    def set_due(self, task_id, due):
        self.execute("UPDATE tasks SET due = ? WHERE id = ?", (due.isoformat() if due else None, task_id))

    def tasks_done_between(self, start: float, end: float) -> list[dict]:
        return self.rows("SELECT * FROM tasks WHERE status = ? AND done_at >= ? AND done_at < ? ORDER BY done_at",
                         (DONE, start, end))

    def tasks_created_between(self, start: float, end: float) -> list[dict]:
        return self.rows("SELECT * FROM tasks WHERE created >= ? AND created < ? ORDER BY created", (start, end))
