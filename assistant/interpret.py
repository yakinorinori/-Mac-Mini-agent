"""ルールで読めなかった音声の依頼を、ローカルLLMで「決まった言い方」に言い換えて、もう一度ルールで読む。

例:「企画書のやつ片付いたよ」→「3番終わった」、「さっきコンビニで千五百円くらい使っちゃった」→「コンビニ 1500円」、
「来週火曜あたり2時ごろ渋谷で打ち合わせ入ってる」→「来週の火曜 2時に渋谷で打ち合わせ」（AI秘書の提案になり、登録はボタン）
- LLMは言い換えるだけ。登録や完了はこれまでと同じルールが行い、取り消しボタンや承認ボタンもそのまま付く
- 言い換えた結果は「🧠 〜と受け取りました」と必ず見せる
- 言い換えに元の依頼にない数（金額、時刻、日付）が入ったら使わない（LLMの思い込みで金額などを作らない）
- URL、宛先（@）、返信案は言い換えの対象にしない
- タスクやお金などアシスタントの話らしい時だけLLMを呼ぶ（ほかの依頼を遅くしないため）
ローカルLLM（Ollama）だけを使い、外部のAIサービスへは送らない。`/understand off` で止められる。
"""
import re

from config import MODEL_ROUTER

from assistant import llm
from assistant.runtime import RT

SETTING = "understand"
MAX_TEXT = 200
MAX_TASKS = 20

# アシスタントの話らしい言葉。これがない依頼はLLMを呼ばずに通常の処理へ
_HINT = re.compile(
    r"タスク|やること|やらな|しなきゃ|しないと|忘れ|片付|終わっ|おわっ|済んだ|済ませ|完了|"
    r"円|払っ|買っ|使っ|出費|支出|家計|レシート|"
    r"メモ|覚えて|書き留め|リマインド|知らせ|教えて|毎日|毎週|毎月|平日|"
    r"予定に入れ|時間を取|空き|空い|あいた|暇|ひま|"
    r"振り返|ニュース|天気|傘|チェックリスト|持ち物|"
    r"予定|打ち合わせ|打合せ|会議|ミーティング|面談|面接|病院|歯医者|美容院|約束|待ち合わせ|会う|行く|出かけ|時に|時から|時頃"
)
_NUMBER = re.compile(r"\d+")
_FORBIDDEN = re.compile(r"https?://|www\.|@|＠|返信案|\n")

FORMS = """\
- タスクを追加: 「タスク追加: 内容 期限まで」（期限がなければ「タスク追加: 内容」。期限は「金曜」「来週の月曜」「1月10日」「月末」など元の言い方のまま）
- タスクを完了: 「N番終わった」（Nは下のタスク一覧の番号）
- タスクの一覧: 「タスク」
- 空き時間に何をするか: 「N分空いた」または「今何やればいい」
- タスクの時間をカレンダーに取る: 「N番を予定に入れて」、まとめてなら「今週のタスクを空き時間に入れて」
- お金を使った: 「品目 金額円」（例: ランチ 950円）
- 支出の集計: 「今月の支出」または「先月の支出」
- 繰り返しのリマインド: 「毎日7時に内容をリマインドして」（毎日、平日、土日、毎週火曜、毎月5日、月末）
- メモ: 「メモ、内容」
- 天気: 「今日の天気」「明日の天気」
- 振り返り: 「今日の振り返り」「今週の振り返り」
- ニュース: 「ニュース」
- カレンダーに予定を入れる: 「日付 時刻に場所で用件」（例: 来週の火曜 2時に渋谷で打ち合わせ、1月10日 午後3時に会議）。
  その日のうちにやる用事は「日付中に用件」（例: 金曜中に請求書を送る）。日付と時刻は依頼の言い方のまま使う"""


def enabled() -> bool:
    return RT.planner is not None and RT.db.get(SETTING, "on") != "off"


def worth_asking(text: str) -> bool:
    s = text.strip()
    return bool(s) and len(s) <= MAX_TEXT and not _FORBIDDEN.search(s) and bool(_HINT.search(s))


def build_prompt(text: str, tasks) -> str:
    task_lines = "\n".join(f"{t['id']}. {t['title']}" for t in tasks[:MAX_TASKS]) or "（なし）"
    return (
        "あなたは個人用アシスタントの受付です。利用者が話した依頼を、下の「決まった言い方」のどれか1つに言い換えてください。\n"
        "どれにも当てはまらない、または自信がない時は null にしてください。\n"
        "金額、時刻、日付、番号は、依頼に出てきたものだけを使ってください。推測して作らないでください。\n\n"
        f"決まった言い方:\n{FORMS}\n\n"
        f"未完了のタスク一覧（番号. 内容）:\n{task_lines}\n\n"
        f"依頼: {text}\n\n"
        '形式: {"text": "言い換えた文"} または {"text": null}'
    )


def check(rewritten, original: str, tasks) -> str | None:
    """言い換えを使ってよいか確かめる。よければ1行の文、だめなら None。"""

    if not isinstance(rewritten, str):
        return None
    s = rewritten.strip().strip("「」\"'")
    if not s or len(s) > MAX_TEXT or _FORBIDDEN.search(s) or s == original.strip():
        return None

    task_ids = {str(t["id"]) for t in tasks}
    allowed = set(_NUMBER.findall(original))
    today = RT.now().date()
    # 「10日の14時」→「1月10日 14時」のように補ってよい月は、今月と来月だけ
    months = {str(today.month), str(today.month % 12 + 1)}
    for match in _NUMBER.finditer(s):
        number = match.group(0)
        after = s[match.end():match.end() + 1]
        if number in allowed or (after == "番" and number in task_ids) or (after == "月" and number in months):
            continue
        return None
    return s


def rewrite(text: str) -> str | None:
    """決まった言い方に言い換える。使えなければ None（LLMの失敗も None）。"""

    tasks = RT.db.open_tasks()
    try:
        data = llm.ask_json(build_prompt(text, tasks), model=MODEL_ROUTER["medium"])
    except llm.LLMError:
        return None
    if not isinstance(data, dict):
        return None
    return check(data.get("text"), text, tasks)
