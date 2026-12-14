"""永久禁言：主人回复群消息发送「永久禁言」，或私聊发送「在群<群号>禁言<QQ>」，
禁言该人 30 天并后台撤回其在目标群的全部消息。

设置记录存在 data/permanent_mute.db；每 20 天自动再禁言 30 天，失败、重启或 Bot
离线后会在后续检查 / 重连时补上。仅限主人使用。
"""

import asyncio
import re
import sqlite3
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import nonebot
from nonebot import get_driver, on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    MessageEvent,
    PrivateMessageEvent,
)
from nonebot.log import logger

from plugin.src.guard import is_master
from plugin.src.ops import ops

ROOT = Path(__file__).resolve().parents[2]
DATA, LOG = ROOT / "data", ROOT / "log"
DATA.mkdir(exist_ok=True)
LOG.mkdir(exist_ok=True)
DB = DATA / "permanent_mute.db"

MUTE = 30 * 24 * 3600  # 每次禁言 30 天
RENEW = 20 * 24 * 3600  # 每隔 20 天续期
TICK = 3600  # 秒：没有 Bot 重连时，后台最多隔多久检查一次到期记录
COMMAND = "永久禁言"
PRIVATE_COMMAND = re.compile(r"在群\s*(\d+)\s*禁言\s*(\d+)")

matcher = on_message()
_wake = asyncio.Event()
_task: asyncio.Task | None = None


def log(kind: str, text: str):
    with (LOG / f"{kind}.log").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB)
    db.execute(
        "CREATE TABLE IF NOT EXISTS mutes ("
        "group_id INTEGER NOT NULL, qq INTEGER NOT NULL, last_at INTEGER NOT NULL, "
        "PRIMARY KEY (group_id, qq))"
    )
    return db


def mark(group_id: int, qq: int, at: int):
    with _connect() as db:
        db.execute(
            "INSERT INTO mutes VALUES (?, ?, ?) "
            "ON CONFLICT(group_id, qq) DO UPDATE SET last_at = excluded.last_at",
            (group_id, qq, at),
        )


def due(now: int) -> list[tuple[int, int]]:
    with _connect() as db:
        rows = db.execute(
            "SELECT group_id, qq FROM mutes WHERE last_at <= ? "
            "ORDER BY last_at, group_id, qq",
            (now - RENEW,),
        ).fetchall()
    return [(int(group_id), int(qq)) for group_id, qq in rows]


async def set_permanent(bot: Bot, group_id: int, qq: int) -> bool:
    """禁言 30 天、记录续期时间并后台撤回该人消息；禁言失败返回 False。"""
    if not await ops.mute(bot, group_id, qq, MUTE, force=True):
        return False
    ops.purge(bot, group_id, qq, "永久禁言")
    mark(group_id, qq, int(time.time()))
    log("mute", f"{group_id} {qq} 设置永久禁言，禁言 {MUTE} 秒")
    return True


async def renew_due() -> int:
    """给到期的人再禁言 30 天；失败的不更新记录，等下次检查重试。"""
    bots = list(nonebot.get_bots().values())
    if not bots:
        return 0
    renewed = 0
    for group_id, qq in due(int(time.time())):
        for bot in bots:
            if await ops.mute(bot, group_id, qq, MUTE, force=True):
                mark(group_id, qq, int(time.time()))
                renewed += 1
                log("mute", f"{group_id} {qq} 永久禁言续期，禁言 {MUTE} 秒")
                break
        else:
            log("mute", f"{group_id} {qq} 永久禁言续期失败")
    return renewed


async def _loop():
    while True:
        try:
            await renew_due()
        except Exception:
            logger.exception("永久禁言续期异常")
        try:
            await asyncio.wait_for(_wake.wait(), TICK)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


driver = get_driver()


@driver.on_startup
async def _start():
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop())


@driver.on_bot_connect
async def _connected():
    _wake.set()


@driver.on_shutdown
async def _stop():
    global _task
    task, _task = _task, None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@matcher.handle()
async def _(bot: Bot, event: MessageEvent):
    if not is_master(event.user_id):
        return
    text = event.get_plaintext().strip()
    if isinstance(event, GroupMessageEvent):
        if text != COMMAND:
            return
        reply = event.reply
        if reply is None:
            await matcher.finish("请回复要永久禁言的人的消息")
            return
        group_id = event.group_id
        target = reply.sender.user_id or 0
    elif isinstance(event, PrivateMessageEvent):
        matched = PRIVATE_COMMAND.fullmatch(text)
        if matched is None:
            return
        group_id, target = int(matched[1]), int(matched[2])
    else:
        return
    if group_id <= 0:
        await matcher.finish("群号无效")
    if target <= 0:
        await matcher.finish("查不到要永久禁言的人")
    if target == event.self_id:
        await matcher.finish("不能永久禁言机器人自己")
    if is_master(target):
        await matcher.finish("不能永久禁言主人")
    if await set_permanent(bot, group_id, target):
        await matcher.finish(f"已永久禁言 QQ {target}（群 {group_id}），正在撤回其消息")
    await matcher.finish(
        f"永久禁言失败：群 {group_id} QQ {target}，请确认机器人在群内且有管理员权限、目标在群中"
    )
