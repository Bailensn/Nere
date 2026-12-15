"""群文件检测：命中 Forbidden.json 的群文件会被删除（撤回），并按次数阶梯禁言/踢黑。

全程不发送任何消息，只写 log/ 下的日志；违规次数持久化在 data/file_counter.db。
"""

import re
import sqlite3
from datetime import datetime
from pathlib import Path

from nonebot import on_message, on_notice
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    GroupUploadNoticeEvent,
)

from plugin.src.Core.forward import iter_forward
from plugin.src.Core.guard import is_exempt, is_master
from plugin.src.Core.ops import ops

ROOT = Path(__file__).resolve().parents[3]
DATA, LOG = ROOT / "data", ROOT / "log"
DATA.mkdir(exist_ok=True)
LOG.mkdir(exist_ok=True)
DB = DATA / "file_counter.db"

# 第 1 次禁言 1 小时，第 2 次禁言 1 天，第 3 次踢黑（踢出并拒绝再次加群）
STEPS = [60 * 60, 24 * 60 * 60, "ban"]

SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}

try:
    import simdjson as _json
except ImportError:  # 部署环境没装 pysimdjson 时退回标准库，规则照常生效
    import json as _json


def parse_size(value) -> int:
    """支持 1073741824、"1G"、">=1G" 三种写法。"""
    if isinstance(value, (int, float)):
        return int(value)
    matched = re.fullmatch(r"(?:>=\s*)?(\d+(?:\.\d+)?)\s*([KMGT]?)B?", str(value).strip(), re.I)
    return int(float(matched.group(1)) * SIZE_UNITS[matched.group(2).upper()]) if matched else 0


# Forbidden.json 格式：{"extensions": [".apk", ...], "no_extension": true, "lazy": true, "min_size": "1G"}
CONFIG = _json.loads(Path(__file__).with_name("Forbidden.json").read_text("utf-8"))
EXTS: set[str] = {"." + str(ext).strip().lstrip(".").lower() for ext in CONFIG.get("extensions", [])}
NO_EXT = bool(CONFIG.get("no_extension", False))
LAZY = bool(CONFIG.get("lazy", True))  # 懒惰识别：文件名里带 .apk 就算，不要求在结尾
MIN_SIZE = parse_size(CONFIG.get("min_size", 0))

notice_matcher = on_notice()
message_matcher = on_message()


def to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def human_size(size: int) -> str:
    for unit in ("T", "G", "M", "K"):
        base = SIZE_UNITS[unit]
        if size >= base:
            return f"{size / base:.1f}{unit}"
    return f"{size}B"


def strip_numeric_tail(name: str) -> str:
    """去掉末尾的纯数字后缀：app.apk.1 -> app.apk，x.zip.001 -> x.zip。"""
    while True:
        stem, dot, tail = name.rpartition(".")
        if not dot or not tail.isdigit() or not stem:
            return name
        name = stem


def detect(name: str, size: int) -> str | None:
    """命中规则时返回原因，未命中返回 None。"""
    lower = name.lower()
    base = strip_numeric_tail(lower)
    for ext in sorted(EXTS, key=len, reverse=True):
        hit = ext in lower if LAZY else (lower.endswith(ext) or base.endswith(ext))
        if hit:
            return f"后缀 {ext}"
    if NO_EXT and not Path(name).suffix:
        return "无后缀"
    if MIN_SIZE and size >= MIN_SIZE:
        return f"大小 {human_size(size)}"
    return None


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


async def punish(bot: Bot, group_id: int, user_id: int, why: str):
    if not ops.available(group_id, user_id):
        return
    n = bump(group_id, user_id)
    step = STEPS[min(n, len(STEPS)) - 1]
    if step == "ban":
        if await ops.ban(bot, group_id, user_id):
            reset(group_id, user_id)
            log("ban", f"{group_id} {user_id} 第{n}次 踢黑（{why}），计数器已清空")
    elif await ops.mute(bot, group_id, user_id, step):
        log("mute", f"{group_id} {user_id} 第{n}次 禁言{step}秒（{why}）")


@notice_matcher.handle()
async def _(bot: Bot, event: GroupUploadNoticeEvent):
    if not isinstance(event, GroupUploadNoticeEvent) or event.user_id == event.self_id:
        return
    if is_master(event.user_id):
        return
    file = event.file
    reason = detect(file.name, file.size)
    if not reason or await is_exempt(bot, event):
        return
    deleted = await ops.recall_file(bot, event.group_id, file.id, file.busid)
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回群文件 “{file.name}”（{reason}）"
        + ("，已删除" if deleted else "，删除接口失败"),
    )
    await punish(bot, event.group_id, event.user_id, f"上传群文件 “{file.name}”（{reason}）")


def file_info(data: dict):
    name = str(data.get("file_name") or data.get("file") or data.get("name") or "")
    if not name:
        return None
    return (
        name,
        to_int(data.get("file_size") or data.get("size")),
        data.get("file_id") or data.get("id"),
        data.get("busid"),
    )


async def handle_file(bot: Bot, event: GroupMessageEvent, info, source: str) -> bool:
    name, size, file_id, busid = info
    reason = detect(name, size)
    if not reason:
        return False
    await ops.recall(bot, event.message_id)
    deleted = bool(file_id) and await ops.recall_file(
        bot, event.group_id, str(file_id), to_int(busid)
    )
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回{source} {event.message_id} “{name}”（{reason}）"
        + ("，已删除" if deleted else ""),
    )
    await punish(bot, event.group_id, event.user_id, f"{source} “{name}”（{reason}）")
    return True


@message_matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or event.user_id == event.self_id:
        return
    if await is_exempt(bot, event):
        return
    for seg in event.message:
        if seg.type == "file":
            info = file_info(seg.data)
            if info and await handle_file(bot, event, info, "文件消息"):
                return
    async for segments in iter_forward(bot, event.message):
        for seg in segments:
            if seg["type"] == "file":
                info = file_info(seg["data"])
                if info and await handle_file(bot, event, info, "转发中的文件"):
                    return
