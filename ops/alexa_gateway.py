"""Alexaからの依頼を受け取る窓口（Phase 7）。LLMは使わず、検証してキューへ置くだけ。

経路:
  Echo →（Alexa-hostedスキルのLambda。alexa/lambda_function.py）→ Tailscale Funnel → この窓口
  → state/alexa-requests/ → 本番Botが取り出して通常の依頼として処理し、結果をTelegramへ送る

Funnelで公開するとURLを知っている人は誰でも接続できるので、次をすべて満たす依頼だけを受け付ける:
- POST /alexa、本文 4KB 以下
- X-Agent-Timestamp が前後120秒以内
- X-Agent-Signature が HMAC-SHA256(共有の秘密, "時刻.本文") と一致
- request_id が未使用（同じ依頼の再送を拒否）
- 依頼文が1〜300文字

127.0.0.1 だけで待ち受ける（Funnelがここへ転送する）。依頼文はログに出さない。

    python -m ops.alexa_gateway --new-secret   # 共有の秘密を作って state/alexa.env に保存し、1度だけ表示
    python -m ops.alexa_gateway                # 待ち受け（launchdの com.agent.alexa から起動）
"""
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ops import system

HOST = "127.0.0.1"
DEFAULT_PORT = 8787
PATH = "/alexa"
MAX_BODY_BYTES = 4096
MAX_TEXT_LENGTH = 300
MAX_SKEW_SECONDS = 120
SEEN_LIMIT = 1000
SECRET_NAME = "ALEXA_SHARED_SECRET"
MIN_SECRET_LENGTH = 32


def queue_dir(state: Path) -> Path:
    return state / "alexa-requests"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


class Rejected(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class Gateway:
    """検証とキューへの書き込み。HTTPから切り離してテストできるようにする。"""

    def __init__(self, secret: str, state: Path, clock=time.time):
        if not secret or len(secret) < MIN_SECRET_LENGTH:
            raise ValueError(f"{SECRET_NAME} が未設定か短すぎます（{MIN_SECRET_LENGTH}文字以上）")
        self.secret = secret
        self.state = state
        self.clock = clock
        self._seen = OrderedDict()
        self._lock = threading.Lock()

    def accept(self, headers, body: bytes) -> str:
        """検証してキューへ置く。受け付けたら request_id を返す。だめなら Rejected。"""

        if len(body) > MAX_BODY_BYTES:
            raise Rejected(413, "too large")

        timestamp = headers.get("X-Agent-Timestamp", "")
        signature = headers.get("X-Agent-Signature", "")

        try:
            skew = abs(self.clock() - int(timestamp))
        except ValueError:
            raise Rejected(401, "bad timestamp")

        if skew > MAX_SKEW_SECONDS:
            raise Rejected(401, "stale")

        if not hmac.compare_digest(sign(self.secret, timestamp, body), signature):
            raise Rejected(401, "bad signature")

        try:
            data = json.loads(body)
        except ValueError:
            raise Rejected(400, "bad json")

        request_id = data.get("request_id") if isinstance(data, dict) else None
        text = data.get("text") if isinstance(data, dict) else None

        if not (isinstance(request_id, str) and 0 < len(request_id) <= 200):
            raise Rejected(400, "bad request_id")
        if not (isinstance(text, str) and 0 < len(text.strip()) <= MAX_TEXT_LENGTH):
            raise Rejected(400, "bad text")

        with self._lock:
            if request_id in self._seen:
                raise Rejected(409, "duplicate")
            self._seen[request_id] = True
            while len(self._seen) > SEEN_LIMIT:
                self._seen.popitem(last=False)

        self._enqueue(request_id, text.strip())
        return request_id

    def _enqueue(self, request_id, text):
        directory = queue_dir(self.state)
        directory.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns()}-{hashlib.sha256(request_id.encode()).hexdigest()[:12]}"
        temporary = self.state / f".alexa-{name}.tmp"
        # 依頼文が入るので本人だけが読めるようにする
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"text": text, "received": self.clock()}, handle, ensure_ascii=False)
        os.replace(temporary, directory / f"{name}.json")


def make_handler(gateway: Gateway):

    class Handler(BaseHTTPRequestHandler):
        server_version = "agent"
        sys_version = ""

        def _reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != PATH:
                self._reply(404, {"ok": False})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1

            if not 0 < length <= MAX_BODY_BYTES:
                self._reply(413 if length > MAX_BODY_BYTES else 400, {"ok": False})
                return

            body = self.rfile.read(length)

            try:
                gateway.accept(self.headers, body)
            except Rejected as e:
                print(f"[Alexa] 拒否: {e.status} {e.reason}")
                self._reply(e.status, {"ok": False})
                return

            print(f"[Alexa] 受付: {len(body)}バイト")
            self._reply(200, {"ok": True})

        def do_GET(self):
            self._reply(404, {"ok": False})

        def log_message(self, format, *args):
            # 既定のアクセスログ（送信元やパス）は出さない
            pass

    return Handler


def serve(gateway: Gateway, port=DEFAULT_PORT):
    server = ThreadingHTTPServer((HOST, port), make_handler(gateway))
    print(f"[Alexa] {HOST}:{port}{PATH} で待ち受けます")
    server.serve_forever()


def write_secret(state: Path) -> str:
    """共有の秘密を作り、state/alexa.env（権限600）に保存する。"""

    secret = secrets.token_urlsafe(48)
    path = state / "alexa.env"
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(f"{SECRET_NAME}={secret}\n")
    os.chmod(path, 0o600)
    return secret


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    state = system.state_dir()

    if argv[:1] == ["--new-secret"]:
        secret = write_secret(state)
        print(f"{state / 'alexa.env'} に保存しました。次の値をAlexaスキルの lambda_function.py の SHARED_SECRET に貼ってください:")
        print(secret)
        print("（この値はチャットやGitHubに貼らないでください）")
        return 0

    from dotenv import load_dotenv

    # launchd が AGENT_ENV_FILE に state/alexa.env を指定する
    if os.getenv("AGENT_ENV_FILE"):
        load_dotenv(os.environ["AGENT_ENV_FILE"])

    try:
        gateway = Gateway(os.environ.get(SECRET_NAME, ""), state)
    except ValueError as e:
        print(f"[Alexa] {e}。python -m ops.alexa_gateway --new-secret で作成してください。")
        return 1

    serve(gateway, int(os.environ.get("ALEXA_PORT", DEFAULT_PORT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
