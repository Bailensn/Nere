import re
import sqlite3
import unicodedata
from datetime import datetime
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.Core.forward import iter_forward
from plugin.src.Core.guard import is_exempt
from plugin.src.Core.ops import ops

ROOT = Path(__file__).resolve().parents[3]
DATA, LOG = ROOT / "data", ROOT / "log"
DATA.mkdir(exist_ok=True)
LOG.mkdir(exist_ok=True)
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

# Martian.json：chars 是火星文单字 / 拆字对应，aliases 是拼音 / 缩写对应，
# strip 是词里常见的装饰偏旁 / 假名，protect 是含“沙”的普通词（不当火星文拆）
_MARTIAN = _json.loads(Path(__file__).with_name("Martian.json").read_text("utf-8"))
_CHARS: dict[str, str] = _MARTIAN["chars"]
_ALIASES: dict[str, str] = _MARTIAN["aliases"]
_PROTECT = sorted(_MARTIAN.get("protect", []), key=len, reverse=True)
_STRIP = set(_MARTIAN.get("strip", ""))
_CHAR_KEYS = sorted(_CHARS, key=len, reverse=True)
_ALIAS_KEYS = sorted(_ALIASES, key=len, reverse=True)

# 全角句读先换成「。」当断句，NFKC 后也不会被当成符号删掉；其余符号、空白、零宽字符全删
_SENTENCE = dict.fromkeys(map(ord, "，。！？；：、…—～"), "。")


def _aliases(text: str) -> str:
    def one(m: re.Match) -> str:
        run, out, i = m[0], [], 0
        while i < len(run):
            for key in _ALIAS_KEYS:
                if not run.startswith(key, i):
                    continue
                if key == "s":  # s 后面跟逼算“傻”，否则算“死”（s了）
                    nxt = text[m.start() + i + 1 : m.start() + i + 2]
                    out.append(_ALIASES["s"] if _CHARS.get(nxt, nxt) == "逼" else "死")
                else:
                    out.append(_ALIASES[key])
                i += len(key)
                break
            else:
                return run  # 拼不上就整个原样保留，避免误伤英文单词
        return "".join(out)

    return re.sub(r"[a-z]+", one, text)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.translate(_SENTENCE)).lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch == "。")
    text = _aliases(text)
    for word in _PROTECT:  # 长沙 / 风沙 / 泥沙 这类词里的“沙”不是火星文，整个换成断句符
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


def log(kind: str, text: str):
    with (LOG / f"{kind}.log").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")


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
    if await ops.recall(bot, event.message_id):
        log("recall", f"{event.group_id} {event.user_id} 撤回 {event.message_id} “{word}”")
    if not ops.available(event.group_id, event.user_id):
        return
    n = bump(event.group_id, event.user_id)
    step = RULES[word][min(n, len(RULES[word])) - 1]
    if step == "kick":
        if await ops.kick(bot, event.group_id, event.user_id):
            log("kick", f"{event.group_id} {event.user_id} 第{n}次 踢出")
    elif step == "ban":
        if await ops.ban(bot, event.group_id, event.user_id):
            reset(event.group_id, event.user_id)
            log("ban", f"{event.group_id} {event.user_id} 第{n}次 踢黑，计数器已清空")
    elif await ops.mute(bot, event.group_id, event.user_id, step):
        log("mute", f"{event.group_id} {event.user_id} 第{n}次 禁言{step}秒")
