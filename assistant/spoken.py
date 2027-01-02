"""音声メモやAlexaから来た依頼文の言い回しを、文字で打った時の形にそろえる（LLMを使わない）。

文字起こし（whisper.cpp）やAlexaの聞き取りは、次のような揺れが出る:
- 言いよどみ:「えーと、」「あのー」「じゃあ」
- 丁寧な言い方:「〜してください」「〜してくれる？」「〜をお願いします」
- 漢数字:「三番終わった」「九百五十円」「三十分空いた」「1万2千円」
- 句読点:「3番、終わった。」
ここでは、意味を変えずに消せるものだけを消し、数は単位が付いている時だけ数字に直す。
読み取りの規則（タスク、支出など）は文字の依頼と同じものを使う。
"""
import re

SHORT = 60  # これより短い依頼は、読点も区切りの空白にする（長い口述のメモは句読点を残す）

# 「えーと」などは区切りがなくても消す。「よし」「まあ」などは名前や言葉の一部のことがあるので、区切りがある時だけ
_FILLER = re.compile(
    r"^(?:(?:えー+と?|えっと|ええと|あのー+|うー+ん|んー+)[、,，\s]*"
    r"|(?:え|あの|あー+|まあ|じゃあ|じゃ|よし|ねえ|ちょっと|すみません|すいません)[、,，\s]+)+"
)
_INNER_FILLER = re.compile(r"(?<=[、\s])(?:えーと|えっと|ええと|あのー)[、\s]+")
_POLITE_REQUEST = re.compile(
    r"(?P<te>[てで])(?:ください|下さい|くれる|くれない|くれますか|くれません(?:か)?|もらえる|もらえない|もらえますか|"
    r"もらえません(?:か)?|ほしい|欲しい|ちょうだい)(?:の|かな|ね)?(?P<q>[?？]?)$"
)
_PLEASE = re.compile(r"(?:を|の)?(?:お願い|おねがい)(?:します|しますね|ね|できる|できますか|いたします)?[?？]?$")
_TRAILING = re.compile(r"[。．.!！\s]+$")
_ENDING_PARTICLE = re.compile(r"(?<=[てで])(?:ね|よ|な)$")

# ── 漢数字 ──
_DIGIT = {c: i for i, c in enumerate("〇一二三四五六七八九")} | {"零": 0, "两": 2}
_UNIT = {"十": 10, "百": 100, "千": 1000}
_NUMBER = r"[0-9〇零一二三四五六七八九十百千万]+"
_COUNTER = r"時間|週間|ヶ月|か月|カ月|円|番|分|時|日|月|件|個|回|人|歳|年"
_NUMERAL = re.compile(rf"(?P<n>{_NUMBER})(?P<c>{_COUNTER})")
# 数ではない言葉（「一番大事」「一時的」「十分ある」「一日中」など）
_NOT_NUMBER_AFTER = {
    "番": re.compile(r"^(?:大事|大切|重要|好き|いい|良い|上|下|先|最初|最後|近い|早い|多い|安い|高い|気に)"),
    "時": re.compile(r"^(?:的|期|代|間|停止|保存|帰国)"),
    "日": re.compile(r"^(?:中|一日)"),
    "分": re.compile(r"^(?:に|な|だ|です|でしょう|じゃ|すぎ|過ぎ|かも|ある|あります|わかる|分かる|理解|気をつけ)"),
}
# 「十分」は「じゅうぶん」のことが多いので、時間の言い方が続く時だけ数にする
_JUPPUN = re.compile(r"^(?:空|あい|後|前|間|くらい|ぐらい|ほど|程度|だけ|で|待)")


def kanji_number(text: str):
    """「九百五十」「1万2千」「二十」を数にする。読めなければ None。"""

    if not re.search(r"[〇零一二三四五六七八九十百千万]", text):
        return None

    def below_man(part):
        total, current, seen = 0, 0, False
        for char in part:
            if char.isdigit():
                current, seen = current * 10 + int(char), True
            elif char in _DIGIT:
                current, seen = current * 10 + _DIGIT[char], True
            elif char in _UNIT:
                total += (current or 1) * _UNIT[char]
                current, seen = 0, True
            else:
                return None
        return total + current if seen else 0

    if text.count("万") > 1:
        return None
    high, _, low = text.partition("万")
    if "万" in text:
        upper = below_man(high) if high else 1
        lower = below_man(low) if low else 0
        if upper is None or lower is None:
            return None
        return upper * 10000 + lower
    return below_man(text)


def _replace_numeral(match):
    number, counter = match.group("n"), match.group("c")
    after = match.string[match.end():]

    if number.isdigit():
        return match.group(0)
    if number == "十" and counter == "分" and not _JUPPUN.match(after):
        return match.group(0)
    if len(number) == 1 and counter in _NOT_NUMBER_AFTER and _NOT_NUMBER_AFTER[counter].match(after):
        return match.group(0)
    # 「一番」は「1番のタスク」の時だけ（「一番〜」は「最も」の意味が多い）
    if number == "一" and counter == "番" and not re.match(r"^(?:の?タスク|を|は|、|\s|終わ|おわ|完了|済|やった|$)", after):
        return match.group(0)

    value = kanji_number(number)
    return match.group(0) if value is None else f"{value}{counter}"


def normalize(text: str) -> str:
    """音声から来た依頼文を、文字で打った時の形に近づける。"""

    s = text.strip()
    if not s:
        return s

    s = _FILLER.sub("", s)
    s = _INNER_FILLER.sub("", s)
    s = _NUMERAL.sub(_replace_numeral, s)
    s = _TRAILING.sub("", s)
    s = _PLEASE.sub("", s)
    s = _POLITE_REQUEST.sub(lambda m: m.group("te") + m.group("q"), s)
    s = _ENDING_PARTICLE.sub("", s)
    s = _TRAILING.sub("", s)

    if len(s) <= SHORT and "\n" not in s:
        # 「3番、終わった」→「3番 終わった」。文中の読点と句点を区切りにする（メモの「メモ、」は残る）
        head, sep, rest = s.partition("、") if s.startswith(("メモ", "memo")) else ("", "", s)
        rest = re.sub(r"\s*[、，,。]\s*", " ", rest).strip()
        s = f"{head}{sep}{rest}" if sep else rest

    return s.strip() or text.strip()
