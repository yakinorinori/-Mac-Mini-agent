"""Alexa-hostedスキルのLambda。Alexaの依頼をMac miniの窓口（ops/alexa_gateway.py）へ渡すだけ。

このファイルをAlexa開発者コンソールのコードエディタ（lambda/lambda_function.py）に貼り、
SHARED_SECRET と GATEWAY_URL を書き換えてデプロイする。書き換えたものはGitHubに上げない。

- 標準ライブラリだけで動く（ask-sdk は使わない）
- Mac miniの処理（ローカルLLM）は時間がかかるので、ここでは待たずに「受け付けました」と答える
- 結果はMac miniの本番BotがTelegramへ送る
"""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

# ── ここを書き換える ─────────────────────────────
SHARED_SECRET = "ここに python -m ops.alexa_gateway --new-secret の値を貼る"
GATEWAY_URL = "https://ここにMac miniのFunnelの名前.ts.net/alexa"
SKILL_ID = ""  # 任意。amzn1.ask.skill.… を入れると、ほかのスキルからの呼び出しを拒否する
# ──────────────────────────────────────────────

TIMEOUT_SECONDS = 4
INTENT = "RequestIntent"
SLOT = "query"

HELP = "ご用件をどうぞ。例えば、画面のスクショを撮って、のように話しかけてください。結果はテレグラムに送ります。"


def speak(text, end=True, reprompt=None):
    response = {"outputSpeech": {"type": "PlainText", "text": text}, "shouldEndSession": end}
    if reprompt:
        response["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    return {"version": "1.0", "response": response}


def forward(text, request_id, now=None, opener=urllib.request.urlopen):
    """Mac miniの窓口へ署名付きで送る。受け付けられたら True。"""

    body = json.dumps({"text": text, "request_id": request_id}, ensure_ascii=False).encode("utf-8")
    timestamp = str(int(now if now is not None else time.time()))
    signature = hmac.new(SHARED_SECRET.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    request = urllib.request.Request(
        GATEWAY_URL, data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Agent-Timestamp": timestamp, "X-Agent-Signature": signature},
    )

    try:
        with opener(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError) as e:
        # 依頼文は出さない
        print("forward failed:", type(e).__name__)
        return False


def lambda_handler(event, context, forwarder=forward):
    application = (((event.get("session") or {}).get("application") or {}).get("applicationId")
                   or ((event.get("context") or {}).get("System", {}).get("application", {}).get("applicationId")))
    if SKILL_ID and application != SKILL_ID:
        raise ValueError("unexpected skill")

    request = event.get("request") or {}
    kind = request.get("type")

    if kind == "LaunchRequest":
        return speak("ご用件をどうぞ。", end=False, reprompt=HELP)

    if kind == "SessionEndedRequest":
        return {"version": "1.0", "response": {}}

    if kind != "IntentRequest":
        return speak("すみません、わかりませんでした。")

    intent = request.get("intent") or {}
    name = intent.get("name")

    if name == "AMAZON.HelpIntent":
        return speak(HELP, end=False, reprompt=HELP)
    if name in ("AMAZON.CancelIntent", "AMAZON.StopIntent"):
        return speak("わかりました。")
    if name != INTENT:
        return speak("すみません、もう一度お願いします。", end=False, reprompt=HELP)

    text = (((intent.get("slots") or {}).get(SLOT) or {}).get("value") or "").strip()

    if not text:
        return speak("ご用件が聞き取れませんでした。もう一度お願いします。", end=False, reprompt=HELP)

    if forwarder(text, request.get("requestId") or f"{time.time_ns()}"):
        return speak("受け付けました。結果はテレグラムに送ります。")

    return speak("マックミニにつながりませんでした。しばらくしてから、もう一度お願いします。")
