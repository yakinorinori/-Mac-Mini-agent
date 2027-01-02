"""Mail.app の未読メール（受信箱）を読み、ローカルLLMで要約する。

読むのは差出人と件名だけ（本文は読まない）。要約はMac内のローカルLLMで行い、外部へは送らない。
初回はmacOSの「オートメーション」でMailの操作の許可が必要。/mailbrief on で有効にした時だけ動く。
"""
from agent.process import CommandError, run_command

from assistant import llm

MAX_MESSAGES = 30
TIMEOUT_SECONDS = 90

# 件数と、先頭 maxCount 件の「差出人<TAB>件名」を返す。値はスクリプトに埋め込まず引数で渡す
SCRIPT = """
on run argv
    set maxCount to (item 1 of argv) as integer
    tell application "Mail"
        set unreadList to (messages of inbox whose read status is false)
        set total to count of unreadList
        set output to (total as string)
        set limitCount to total
        if limitCount > maxCount then set limitCount to maxCount
        repeat with i from 1 to limitCount
            set m to item i of unreadList
            set output to output & linefeed & (sender of m) & tab & (subject of m)
        end repeat
    end tell
    return output
end run
"""


class MailError(Exception):
    pass


def unread(max_messages=MAX_MESSAGES, run=run_command):
    """(未読の件数, [{"sender", "subject"}]) を返す。"""

    try:
        result = run(["osascript", "-e", SCRIPT, str(max_messages)], timeout=TIMEOUT_SECONDS)
    except CommandError as e:
        raise MailError(f"Mailを読めませんでした（{e}）") from None

    lines = (result.stdout or "").strip().splitlines()
    if not lines or not lines[0].strip().isdigit():
        raise MailError("Mailの結果を読めませんでした")

    messages = []
    for line in lines[1:]:
        sender, _, subject = line.partition("\t")
        messages.append({"sender": sender.strip()[:100], "subject": subject.strip()[:200]})
    return int(lines[0]), messages


def summarize(total, messages) -> str:
    """重要そうなものを3〜5行にまとめる。LLMが使えなければ件名を並べる。"""

    if total == 0:
        return "📭 未読メールはありません。"

    head = f"📬 未読メール {total}件"
    listing = "\n".join(f"- {m['sender']}: {m['subject']}" for m in messages)

    try:
        summary = llm.ask_text(
            "次は受信箱の未読メールの差出人と件名です。返信や対応が必要そうなもの、期限があるもの、"
            "重要な通知を優先して、日本語で3〜5行の箇条書きにまとめてください。広告やお知らせは「その他」にまとめてください。"
            f"\n\n{listing}"
        )
    except llm.LLMError:
        summary = "\n".join(f"・{m['sender']}: {m['subject']}" for m in messages[:5])
        if len(messages) > 5:
            summary += f"\n・ほか{len(messages) - 5}件"

    return f"{head}\n{summary}"
