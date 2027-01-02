"""ローカルLLM（Ollama）への問い合わせ。外部のAIサービスへは送らない。

要約や下書きのように「多少の揺れは許せる」処理だけに使う。日付や金額など正確さが要るものはルールで読む。
"""
import json
import re

from config import MODEL_ROUTER

from assistant.runtime import RT

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
MAX_PROMPT_CHARS = 12000


class LLMError(Exception):
    pass


def ask_text(prompt: str, model: str | None = None, temperature=0.3) -> str:
    if RT.planner is None:
        raise LLMError("ローカルLLMが使えません")

    try:
        response = RT.planner.ollama_client.chat.completions.create(
            model=model or MODEL_ROUTER["medium"],
            messages=[{"role": "user", "content": prompt[:MAX_PROMPT_CHARS]}],
            temperature=temperature,
        )
    except Exception as e:
        raise LLMError(f"ローカルLLMの呼び出しに失敗しました（{type(e).__name__}）") from None

    return _THINK.sub("", response.choices[0].message.content or "").strip()


def ask_json(prompt: str, model: str | None = None):
    """JSONで答えさせて読む。読めなければ LLMError。"""

    text = ask_text(prompt + "\n\nJSONだけを出力してください。", model=model, temperature=0)

    if text.startswith("```"):
        text = text.split("```")[1].removeprefix("json")

    try:
        return json.loads(text.strip())
    except ValueError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except ValueError:
                pass
    raise LLMError("ローカルLLMの答えを読めませんでした")
