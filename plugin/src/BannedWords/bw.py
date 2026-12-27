import re
import sqlite3
import unicodedata
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.Core.Log import journal
from plugin.src.Core.Log.devlog import duration, log
from plugin.src.Core.Common.forward import iter_forward
from plugin.src.Core.Common.guard import is_exempt
from plugin.src.Core.Common.names import event_name, fetch_name
from plugin.src.Core.Manage.ops import ops

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "bannedwords_counter.db"

try:
    import simdjson as _json
except ImportError:  # 部署环境没装 pysimdjson 时退回标准库，规则照常生效
    import json as _json

# BannedWords.json 格式：{"词": [禁言秒数..., "kick"(踢出), "ban"(踢黑并清空计数)]}
RULES: dict[str, list] = {
    word: [s if s in ("kick", "ban") else eval(str(s)) for s in steps]
    for word, steps in _json.loads(
        Path(__file__).with_name("BannedWords.json").read_text("utf-8")
    ).items()
}

# Martian.json：chars 是常用火星文 / 繁体 / 拆字对应，aliases 是常见拼音 / 缩写，
# protect 是含“沙”的普通词（不当火星文拆），strip 是常被插在词里的装饰符号
_MARTIAN = _json.loads(Path(__file__).with_name("Martian.json").read_text("utf-8"))
_CHARS: dict[str, str] = _MARTIAN["chars"]
_ALIASES: dict[str, str] = _MARTIAN["aliases"]
_PROTECT = _MARTIAN.get("protect", [])
_STRIP = set(_MARTIAN.get("strip", ""))
_CHAR_KEYS = sorted(_CHARS, key=len, reverse=True)
_ALIAS_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(map(re.escape, sorted(_ALIASES, key=len, reverse=True)))
    + r")(?![a-z0-9])"
)

# 全角句读先换成「。」当断句，NFKC 后也不会被当成符号删掉；其余符号、空白、零宽字符全删
_SENTENCE = dict.fromkeys(map(ord, "，。！？；：、…—～"), "。")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.translate(_SENTENCE)).lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch == "。")
    text = _ALIAS_RE.sub(lambda m: _ALIASES[m[0]], text)
    for word in _PROTECT:  # 长沙 / 风沙 / 泥沙 这类词里的“沙”不是火星文
        text = text.replace(word, "。")
    for src in _CHAR_KEYS:
        text = text.replace(src, _CHARS[src])
    return "".join(ch for ch in text if ch not in _STRIP)


_CANON = [(normalize(word), word) for word in RULES]

matcher = on_message()


def detect(text: str) -> list[str]:
    text = normalize(text)
    return [word for key, word in _CANON if key in text]


def bump(group_id: int, qq: int) -> int:
    table = f"group_{group_id}"
    with sqlite3.connect(DB) as db:
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} (qq INTEGER PRIMARY KEY, count INTEGER NOT NULL)")
        db.execute(f"INSERT INTO {table} VALUES (?, 1) ON CONFLICT(qq) DO UPDATE SET count = count + 1", (qq,))
        return db.execute(f"SELECT count FROM {table} WHERE qq = ?", (qq,)).fetchone()[0]


def reset(group_id: int, qq: int):
    with sqlite3.connect(DB) as db:
        db.execute(f"DELETE FROM group_{group_id} WHERE qq = ?", (qq,))


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent):
        return
    if await is_exempt(bot, event):
        return
    words = detect(event.get_plaintext())
    if not words:
        async for segments in iter_forward(bot, event.message):
            text = "".join(s["data"].get("text", "") for s in segments if s["type"] == "text")
            words = detect(text)
            if words:
                break
    if not words:
        return
    word = words[0]
    journal.trigger(event, "违禁词", f"命中“{word}”")
    if await ops.recall(bot, event.message_id):
        log("recall", f"{event.group_id} {event.user_id} 撤回 {event.message_id} “{word}”")
    if not ops.available(event.group_id, event.user_id):
        return
    name = event_name(event) or await fetch_name(bot, event.group_id, event.user_id)
    n = bump(event.group_id, event.user_id)
    step = RULES[word][min(n, len(RULES[word])) - 1]
    reason = f"命中违禁词“{word}”"
    if step == "kick":
        if await ops.kick(bot, event.group_id, event.user_id, announce=True):
            log(
                "kick",
                f"{event.group_id} {event.user_id} 第{n}次 踢出",
                nickname=name,
                action="踢出",
                reason=reason,
                counter=n,
                source=event,
            )
    elif step == "ban":
        if await ops.ban(bot, event.group_id, event.user_id, announce=True):
            reset(event.group_id, event.user_id)
            log(
                "ban",
                f"{event.group_id} {event.user_id} 第{n}次 踢黑，计数器已清空",
                nickname=name,
                action="踢黑",
                reason=reason,
                counter=0,
                source=event,
            )
    elif await ops.mute(bot, event.group_id, event.user_id, step):
        log(
            "mute",
            f"{event.group_id} {event.user_id} 第{n}次 禁言{step}秒",
            nickname=name,
            action=f"禁言{duration(step)}",
            reason=reason,
            counter=n,
            source=event,
        )
