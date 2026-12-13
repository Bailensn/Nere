"""刷屏检测：同一用户连续发送相同 / 嵌套重复的消息达到阈值时，先按违禁词阶梯处罚，再并发撤回从开始刷屏到当前的所有消息。

图片按张数算；纯表情消息（没有文字）和文字消息按条数算，文字先取最小重复单元再比较，
所以“67❤️”和“67❤️67❤️67❤️...”算同一种。相邻两次发言间隔超过 window 秒就重新计数。
阈值在 Flood.json；阶梯与违禁词一致：30 分钟 -> 5 小时 -> 1 天 -> 踢出 -> 踢黑。
违规次数持久化在 data/flood_counter.db。
"""

import asyncio
import sqlite3
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.guard import is_exempt
from plugin.src.ops import ops

ROOT = Path(__file__).resolve().parents[3]
DATA, LOG = ROOT / "data", ROOT / "log"
DATA.mkdir(exist_ok=True)
LOG.mkdir(exist_ok=True)
DB = DATA / "flood_counter.db"

# 与违禁词阶梯一致：第 1 次禁言 30 分钟，第 2 次 5 小时，第 3 次 1 天，第 4 次踢出，第 5 次踢黑
STEPS = [30 * 60, 5 * 3600, 24 * 3600, "kick", "ban"]
RECALL_WORKERS = 5  # 撤回时最多同时发几个请求

try:
    import simdjson as _json
except ImportError:  # 部署环境没装 pysimdjson 时退回标准库，规则照常生效
    import json as _json

# Flood.json 格式：{"window": 秒（0 为不限）, "images": 张数, "faces": 条数, "texts": 条数}
CONFIG = _json.loads(Path(__file__).with_name("Flood.json").read_text("utf-8"))
WINDOW = max(0, int(CONFIG.get("window", 300)))
LIMITS = {
    "image": max(1, int(CONFIG.get("images", 10))),
    "face": max(1, int(CONFIG.get("faces", 5))),
    "text": max(1, int(CONFIG.get("texts", 5))),
}
WHY = {"image": "张图片", "face": "个表情消息", "text": "次重复文字"}

# 零宽字符：常被用来隔开刷屏内容
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff"), None)

matcher = on_message()

# (群, QQ) -> (类型, 文字单元, 已计次数, 消息 id, 上次时间)
STREAKS: dict[tuple[int, int], tuple[str, str, int, list[int], float]] = {}


def unit(text: str) -> str:
    """取最小重复单元：'abab' -> 'ab'，'67❤️' * 7 -> '67❤️'。"""
    text = "".join(unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).split())
    n = len(text)
    for size in range(1, n // 2 + 1):
        if n % size == 0 and text[:size] * (n // size) == text:
            return text[:size]
    return text


def signature(event) -> tuple[str, str, int] | None:
    """（类型, 文字单元, 本次计数）；视频 / 语音 / 卡片等不参与，返回 None 断开连续。"""
    images = sum(1 for seg in event.message if seg.type == "image")
    if images:
        return "image", "", images
    text = unit(event.get_plaintext())
    if text:
        return "text", text, 1
    if any(seg.type in ("face", "mface") for seg in event.message):
        return "face", "", 1
    return None


def short(text: str, limit: int = 20) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def why(kind: str, value: str, count: int) -> str:
    return f"连续 {count} {WHY[kind]}" + (f"“{short(value)}”" if kind == "text" else "")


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


async def recall_all(bot: Bot, message_ids: list[int]) -> int:
    """并发撤回这一轮消息，最多同时 RECALL_WORKERS 个请求。"""
    sem = asyncio.Semaphore(RECALL_WORKERS)

    async def one(message_id: int) -> bool:
        async with sem:
            return await ops.recall(bot, message_id)

    return sum(await asyncio.gather(*(one(message_id) for message_id in message_ids)))


async def punish(bot: Bot, group_id: int, user_id: int, reason: str):
    if not ops.available(group_id, user_id):
        return
    n = bump(group_id, user_id)
    step = STEPS[min(n, len(STEPS)) - 1]
    if step == "kick":
        if await ops.kick(bot, group_id, user_id):
            log("kick", f"{group_id} {user_id} 第{n}次 踢出（{reason}）")
    elif step == "ban":
        if await ops.ban(bot, group_id, user_id):
            reset(group_id, user_id)
            log("ban", f"{group_id} {user_id} 第{n}次 踢黑（{reason}），计数器已清空")
    elif await ops.mute(bot, group_id, user_id, step):
        log("mute", f"{group_id} {user_id} 第{n}次 禁言{step}秒（{reason}）")


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or event.user_id == event.self_id:
        return
    if await is_exempt(bot, event):
        return
    key = (event.group_id, event.user_id)
    sig = signature(event)
    if sig is None:
        STREAKS.pop(key, None)
        return
    kind, value, weight = sig
    now = time.monotonic()
    last_kind, last_value, count, ids, last = STREAKS.get(key, ("", "", 0, [], 0.0))
    if last_kind == kind and last_value == value and (not WINDOW or now - last <= WINDOW):
        count += weight
        ids.append(event.message_id)
    else:
        count, ids = weight, [event.message_id]
    if count < LIMITS[kind]:
        STREAKS[key] = (kind, value, count, ids, now)
        return
    STREAKS.pop(key, None)
    reason = why(kind, value, count)
    # 先处罚再撤回，限流挡住的处罚也照样清掉这一轮
    await punish(bot, event.group_id, event.user_id, reason)
    recalled = await recall_all(bot, ids)
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回刷屏消息 {recalled}/{len(ids)} 条（{reason}）",
    )
