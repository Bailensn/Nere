import sqlite3
from datetime import datetime
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.forward import iter_forward
from plugin.src.guard import is_admin_or_owner
from plugin.src.ops import ops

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

matcher = on_message()


def detect(text: str) -> list[str]:
    return [w for w in RULES if w in text]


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
    if await is_admin_or_owner(bot, event):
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
