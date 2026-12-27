"""刷屏检测：同一用户连续发送相同 / 嵌套重复的消息达到阈值时，先按阶梯处罚，再并发撤回从开始刷屏到当前的所有消息。

图片按张数算；纯表情消息按条数算。文字先把连续相同的字符压成一个，再取最小重复单元比较，
所以“67❤️”和“67❤️67❤️67❤️...”算同一种；一条消息里重复了 N 次就算 N 条，重复单元不足 3 个字符时只算 1 条。
相邻两次发言间隔超过 window 秒就重新计数。阈值在 Flood.json；阶梯：1 天 -> 3 天 -> 踢黑。
违规次数持久化在 data/flood_counter.db。
"""

import sqlite3
import time
import unicodedata
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.Core.Log import journal
from plugin.src.Core.Log.devlog import duration, log
from plugin.src.Core.Common.guard import is_exempt
from plugin.src.Core.Common.names import event_name, fetch_name
from plugin.src.Core.Manage.ops import ops

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "flood_counter.db"

# 第 1 次禁言 1 天，第 2 次 3 天，第 3 次踢黑（踢出并拒绝再次加群）
STEPS = [24 * 3600, 3 * 24 * 3600, "ban"]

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
MIN_UNIT = 3  # 一条消息内部重复时，重复单元至少这么长才按次数算，免得“哈哈哈”“hahaha”误伤

matcher = on_message()

# (群, QQ) -> (类型, 文字单元, 已计次数, 消息 id, 上次时间)
STREAKS: dict[tuple[int, int], tuple[str, str, int, list[int], float]] = {}


def compact(text: str) -> str:
    """全角转半角、去零宽和空白，连续相同的字符压成一个。"""
    text = "".join(unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).split())
    return "".join(ch for i, ch in enumerate(text) if i == 0 or ch != text[i - 1])


def unit(text: str) -> str:
    """取最小重复单元：'abab' -> 'ab'，'67❤️' * 7 -> '67❤️'。"""
    text = compact(text)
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
    text = compact(event.get_plaintext())
    if text:
        u = unit(text)
        repeats = len(text) // len(u)
        return "text", u, repeats if len(u) >= MIN_UNIT else 1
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


async def punish(
    bot: Bot, group_id: int, user_id: int, reason: str, nickname: str = "", source=None
):
    if not ops.available(group_id, user_id):
        return
    n = bump(group_id, user_id)
    step = STEPS[min(n, len(STEPS)) - 1]
    if step == "ban":
        if await ops.ban(bot, group_id, user_id, announce=True):
            reset(group_id, user_id)
            log(
                "ban",
                f"{group_id} {user_id} 第{n}次 踢黑（{reason}），计数器已清空",
                nickname=nickname,
                action="踢黑",
                reason=reason,
                counter=0,
                source=source,
            )
    elif await ops.mute(bot, group_id, user_id, step):
        log(
            "mute",
            f"{group_id} {user_id} 第{n}次 禁言{step}秒（{reason}）",
            nickname=nickname,
            action=f"禁言{duration(step)}",
            reason=reason,
            counter=n,
            source=source,
        )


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
    journal.trigger(event, "刷屏", reason)
    name = event_name(event) or await fetch_name(bot, event.group_id, event.user_id)
    # 先处罚再撤回，限流挡住的处罚也照样清掉这一轮
    await punish(bot, event.group_id, event.user_id, reason, name, source=event)
    recalled = await ops.recall_many(bot, ids)
    log("recall", f"{event.group_id} {event.user_id} 撤回刷屏消息 {recalled}/{len(ids)} 条（{reason}）")
