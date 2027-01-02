"""Alexa連携のテスト。窓口は本物のHTTPサーバーで動かし、LambdaとTelegramはモックする。"""
import asyncio
import importlib.util
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from ops import alexa_gateway as gw
from ops.alexa_gateway import Gateway, Rejected

SECRET = "s" * 48
USER = 111
ROOT = Path(__file__).resolve().parent.parent


def _lambda():
    spec = importlib.util.spec_from_file_location("alexa_lambda", ROOT / "alexa" / "lambda_function.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SHARED_SECRET = SECRET
    module.GATEWAY_URL = "https://mac.example.ts.net/alexa"
    return module


def _signed(body: dict, now=1000, secret=SECRET):
    raw = json.dumps(body, ensure_ascii=False).encode()
    timestamp = str(now)
    return {"X-Agent-Timestamp": timestamp, "X-Agent-Signature": gw.sign(secret, timestamp, raw)}, raw


@pytest.fixture
def gateway(tmp_path):
    return Gateway(SECRET, tmp_path, clock=lambda: 1000)


def _queued(state):
    return sorted((state / "alexa-requests").glob("*.json"))


# ── 窓口の検証 ─────────────────────────────────

def test_valid_request_is_queued_privately(gateway, tmp_path):
    headers, body = _signed({"text": "画面のスクショを撮って", "request_id": "r1"})

    assert gateway.accept(headers, body) == "r1"

    files = _queued(tmp_path)
    assert len(files) == 1
    assert json.loads(files[0].read_text()) == {"text": "画面のスクショを撮って", "received": 1000}
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".alexa-*.tmp"))


@pytest.mark.parametrize("mutate, status", [
    (lambda h, b: ({**h, "X-Agent-Signature": "0" * 64}, b), 401),
    (lambda h, b: (h, b.replace("スクショ".encode(), "メール".encode())), 401),  # 本文の改ざん
    (lambda h, b: ({**h, "X-Agent-Timestamp": "abc"}, b), 401),
    (lambda h, b: ({}, b), 401),
])
def test_tampered_requests_are_rejected(gateway, tmp_path, mutate, status):
    headers, body = _signed({"text": "スクショ", "request_id": "r1"})
    headers, body = mutate(headers, body)

    with pytest.raises(Rejected) as e:
        gateway.accept(headers, body)

    assert e.value.status == status
    assert _queued(tmp_path) == []


def test_wrong_secret_is_rejected(gateway):
    headers, body = _signed({"text": "a", "request_id": "r1"}, secret="x" * 48)
    with pytest.raises(Rejected):
        gateway.accept(headers, body)


def test_stale_request_is_rejected(gateway):
    headers, body = _signed({"text": "a", "request_id": "r1"}, now=1000 - gw.MAX_SKEW_SECONDS - 1)
    with pytest.raises(Rejected, match="stale"):
        gateway.accept(headers, body)


def test_replay_is_rejected(gateway, tmp_path):
    headers, body = _signed({"text": "a", "request_id": "r1"})
    gateway.accept(headers, body)

    with pytest.raises(Rejected) as e:
        gateway.accept(headers, body)

    assert e.value.status == 409
    assert len(_queued(tmp_path)) == 1


@pytest.mark.parametrize("payload", [
    {"text": "", "request_id": "r"},
    {"text": "あ" * (gw.MAX_TEXT_LENGTH + 1), "request_id": "r"},
    {"text": "a"},
    {"text": 1, "request_id": "r"},
    ["not", "object"],
])
def test_bad_payloads_are_rejected(gateway, payload):
    headers, body = _signed(payload)
    with pytest.raises(Rejected) as e:
        gateway.accept(headers, body)
    assert e.value.status == 400


def test_oversized_body_is_rejected(gateway):
    headers, body = _signed({"text": "a", "request_id": "r", "pad": "x" * gw.MAX_BODY_BYTES})
    with pytest.raises(Rejected) as e:
        gateway.accept(headers, body)
    assert e.value.status == 413


def test_short_secret_is_refused(tmp_path):
    with pytest.raises(ValueError):
        Gateway("short", tmp_path)


def test_new_secret_file_is_private(tmp_path):
    secret = gw.write_secret(tmp_path)
    path = tmp_path / "alexa.env"
    assert path.read_text() == f"ALEXA_SHARED_SECRET={secret}\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(secret) >= gw.MIN_SECRET_LENGTH


# ── HTTPサーバー ──────────────────────────────

@pytest.fixture
def server(tmp_path):
    gateway = Gateway(SECRET, tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), gw.make_handler(gateway))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{httpd.server_address[1]}", state=tmp_path)
    httpd.shutdown()


def _post(url, headers, body):
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def test_http_accepts_signed_request(server):
    headers, body = _signed({"text": "スクショ", "request_id": "h1"}, now=int(time.time()))
    assert _post(server.url + "/alexa", headers, body) == 200
    assert len(_queued(server.state)) == 1


def test_http_rejects_unsigned_other_paths_and_get(server):
    headers, body = _signed({"text": "スクショ", "request_id": "h2"}, now=int(time.time()))
    assert _post(server.url + "/alexa", {}, body) == 401
    assert _post(server.url + "/other", headers, body) == 404
    try:
        urllib.request.urlopen(server.url + "/alexa", timeout=5)
        status = 200
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 404
    assert _queued(server.state) == []


def test_server_listens_only_on_localhost():
    assert gw.HOST == "127.0.0.1"


# ── Lambda ───────────────────────────────────

def _intent(name, value=None, request_id="amzn-req-1", app="amzn1.ask.skill.mine"):
    intent = {"name": name}
    if value is not None:
        intent["slots"] = {"query": {"name": "query", "value": value}}
    return {
        "session": {"application": {"applicationId": app}},
        "request": {"type": "IntentRequest", "requestId": request_id, "intent": intent},
    }


def _speech(response):
    return response["response"]["outputSpeech"]["text"]


def test_lambda_forwards_request_and_answers_immediately():
    module = _lambda()
    forwarder = MagicMock(return_value=True)

    response = module.lambda_handler(_intent("RequestIntent", "画面のスクショを撮って"), None, forwarder=forwarder)

    forwarder.assert_called_once_with("画面のスクショを撮って", "amzn-req-1")
    assert "受け付けました" in _speech(response)
    assert response["response"]["shouldEndSession"] is True


def test_lambda_reports_unreachable_mac():
    module = _lambda()
    response = module.lambda_handler(_intent("RequestIntent", "スクショ"), None, forwarder=lambda t, r: False)
    assert "つながりませんでした" in _speech(response)


@pytest.mark.parametrize("event, expected", [
    ({"request": {"type": "LaunchRequest"}}, "ご用件をどうぞ"),
    (_intent("AMAZON.HelpIntent"), "テレグラム"),
    (_intent("AMAZON.StopIntent"), "わかりました"),
    (_intent("RequestIntent", ""), "聞き取れませんでした"),
])
def test_lambda_other_requests_are_not_forwarded(event, expected):
    module = _lambda()
    forwarder = MagicMock()
    assert expected in _speech(module.lambda_handler(event, None, forwarder=forwarder))
    forwarder.assert_not_called()


def test_lambda_checks_skill_id_when_set():
    module = _lambda()
    module.SKILL_ID = "amzn1.ask.skill.mine"
    with pytest.raises(ValueError):
        module.lambda_handler(_intent("RequestIntent", "a", app="amzn1.ask.skill.other"), None, forwarder=MagicMock())


def test_lambda_signature_is_accepted_by_gateway(tmp_path):
    """Lambdaの署名と窓口の検証が一致する（同じ共有の秘密）。"""
    module = _lambda()
    gateway = Gateway(SECRET, tmp_path, clock=lambda: 5000)
    seen = {}

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(request, timeout):
        seen["url"] = request.full_url
        gateway.accept(dict(request.header_items()) | {
            "X-Agent-Timestamp": request.get_header("X-agent-timestamp"),
            "X-Agent-Signature": request.get_header("X-agent-signature"),
        }, request.data)
        return Response()

    assert module.forward("メモを開いて", "amzn-req-9", now=5000, opener=opener)
    assert seen["url"] == "https://mac.example.ts.net/alexa"
    assert json.loads(_queued(tmp_path)[0].read_text())["text"] == "メモを開いて"


def test_lambda_network_error_returns_false():
    module = _lambda()

    def opener(request, timeout):
        raise urllib.error.URLError("down")

    assert module.forward("a", "r", opener=opener) is False


def test_interaction_model_is_valid_json():
    model = json.loads((ROOT / "alexa" / "interaction_model_ja-JP.json").read_text())
    intents = {i["name"]: i for i in model["interactionModel"]["languageModel"]["intents"]}
    assert intents["RequestIntent"]["slots"][0]["type"] == "AMAZON.SearchQuery"
    assert all("{query}" in s for s in intents["RequestIntent"]["samples"])


# ── 本番Botの取り出し ───────────────────────────

@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_TELEGRAM_USER_IDS", frozenset({USER}))
    monkeypatch.delenv("ALEXA_TELEGRAM_USER_ID", raising=False)
    handled = []

    async def fake_process_text(update, text, from_voice=False):
        handled.append((update.effective_user.id, text, from_voice))
        await update.message.reply_text("完了しました。")

    monkeypatch.setattr(main, "process_text", fake_process_text)
    monkeypatch.setattr(main, "jobs", main.JobQueue() if hasattr(main, "JobQueue") else __import__("jobs").JobQueue())
    bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock())
    return SimpleNamespace(state=tmp_path, handled=handled, bot=bot)


def _drop(state, text, received):
    Gateway(SECRET, state, clock=lambda: received)._enqueue(f"r-{time.time_ns()}", text)


def _sent(bot):
    return [c.kwargs["text"] for c in bot.send_message.call_args_list]


def _run_inbox(inbox, now):
    async def scenario():
        await main.process_alexa_inbox(inbox.bot, inbox.state, now=now)
        await main.jobs.join()
    asyncio.run(scenario())


def test_inbox_processes_as_owner_voice_request(inbox):
    _drop(inbox.state, "画面のスクショを撮って", 1000)

    _run_inbox(inbox, now=1005)

    assert inbox.handled == [(USER, "画面のスクショを撮って", True)]
    sent = _sent(inbox.bot)
    assert sent[0] == "🗣 Alexaから: 「画面のスクショを撮って」"
    assert "完了しました。" in sent
    assert all(c.kwargs["chat_id"] == USER for c in inbox.bot.send_message.call_args_list)
    assert _queued(inbox.state) == []


def test_old_requests_are_not_run(inbox):
    _drop(inbox.state, "メールを送って", 1000)

    _run_inbox(inbox, now=1000 + main.ALEXA_MAX_AGE_SECONDS + 60)

    assert inbox.handled == []
    assert "実行しませんでした" in _sent(inbox.bot)[0]


def test_broken_files_are_dropped(inbox):
    queue = inbox.state / "alexa-requests"
    queue.mkdir()
    (queue / "1.json").write_text("not json")
    (queue / "2.json").write_text(json.dumps({"text": "a" * 500, "received": 1000}))

    _run_inbox(inbox, now=1000)

    assert inbox.handled == []
    assert list(queue.glob("*.json")) == []


def test_owner_is_required_when_several_users(inbox, monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_TELEGRAM_USER_IDS", frozenset({USER, 222}))
    _drop(inbox.state, "スクショ", 1000)

    _run_inbox(inbox, now=1000)
    assert inbox.handled == []
    assert len(_queued(inbox.state)) == 1  # 送信先が決まるまで消さない

    monkeypatch.setenv("ALEXA_TELEGRAM_USER_ID", "222")
    _run_inbox(inbox, now=1000)
    assert inbox.handled == [(222, "スクショ", True)]


def test_owner_must_be_allowed(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_TELEGRAM_USER_IDS", frozenset({USER}))
    monkeypatch.setenv("ALEXA_TELEGRAM_USER_ID", "999")
    assert main.alexa_owner() is None


def test_only_prod_consumes_inbox(monkeypatch, tmp_path):
    created = []
    monkeypatch.setattr(main, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "restore_scheduled", AsyncMock())

    async def fake_loop(*args):
        return None

    monkeypatch.setattr(main, "heartbeat_loop", fake_loop)
    monkeypatch.setattr(main, "alexa_inbox_loop", lambda *a: created.append("alexa") or fake_loop())

    for name, expected in (("staging", []), ("prod", ["alexa"])):
        created.clear()
        monkeypatch.setenv("AGENT_NAME", name)
        app = SimpleNamespace(bot_data={}, bot=SimpleNamespace())

        async def start():
            await main._on_start(app)
            for task in app.bot_data.values():
                await task

        asyncio.run(start())
        assert created == expected


# ── launchd ──────────────────────────────────

def test_alexa_plist_is_kept_alive_with_own_env(tmp_path):
    import plistlib
    from ops import install
    data = plistlib.loads(install.render_plist("alexa", tmp_path / "ops", tmp_path / "agent"))
    assert data["Label"] == "com.agent.alexa"
    assert data["ProgramArguments"][-2:] == ["-m", "ops.alexa_gateway"]
    assert data["EnvironmentVariables"]["AGENT_ENV_FILE"].endswith("alexa.env")
    assert data["KeepAlive"] is True
    assert "alexa" not in install.AGENT_SERVICES  # 通常の install では起動しない
