"""永久禁言：主人回复群消息发送「永久禁言」，或私聊发送「在群<群号>禁言<QQ>」/「在群<群号>永久禁言<QQ>」，
禁言该人 30 天并后台撤回其在目标群的全部消息。

设置记录存在 data/permanent_mute.db；每 20 天自动再禁言 30 天，失败、重启或 Bot
离线后会在后续检查 / 重连时补上；被外部手动解禁时立即重新禁言 30 天，离线、漏通知
或重禁失败则由后台对账补禁。永久禁言设置仅限主人使用。
"""

import asyncio
import re
import sqlite3
import time
from contextlib import suppress
from pathlib import Path

import nonebot
from nonebot import get_driver, on_message, on_notice
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupBanNoticeEvent,
    GroupMessageEvent,
    MessageEvent,
    PrivateMessageEvent,
)
from nonebot.log import logger

from plugin.src.Core.Log import journal
from plugin.src.Core.Log.devlog import duration, log
from plugin.src.Core.Common.guard import is_master
from plugin.src.Core.Manage.mute_state import fetch_members, parse_members
from plugin.src.Core.Common.names import fetch_name, sender_name
from plugin.src.Core.Manage.ops import ops
from plugin.src.Core.Common.remote import parse_remote
from plugin.src.Core.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[4]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "permanent_mute.db"

MUTE = 30 * 24 * 3600  # 每次禁言 30 天
RENEW = 20 * 24 * 3600  # 每隔 20 天续期
TICK = 3600  # 秒：没有 Bot 重连时，后台最多隔多久检查一次到期记录
COMMAND = "永久禁言"
PRIVATE_COMMAND = re.compile(rf"(?:{COMMAND}|禁言)\s*(\d+)")

matcher = on_message()
notice_matcher = on_notice()
_wake = asyncio.Event()
_task: asyncio.Task | None = None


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


def permanent(group_id: int) -> set[int]:
    """本群已设置永久禁言的 QQ。"""
    with _connect() as db:
        rows = db.execute("SELECT qq FROM mutes WHERE group_id = ?", (group_id,)).fetchall()
    return {int(qq) for (qq,) in rows}


def groups() -> set[int]:
    """存在永久禁言记录的群。"""
    with _connect() as db:
        rows = db.execute("SELECT DISTINCT group_id FROM mutes").fetchall()
    return {int(group_id) for (group_id,) in rows}


def take(group_id: int, qq: int) -> int | None:
    """移除并返回该人的 last_at；没有记录返回 None。"""
    with _connect() as db:
        row = db.execute(
            "SELECT last_at FROM mutes WHERE group_id = ? AND qq = ?", (group_id, qq)
        ).fetchone()
        if row is None:
            return None
        db.execute("DELETE FROM mutes WHERE group_id = ? AND qq = ?", (group_id, qq))
        return int(row[0])


def take_group(group_id: int) -> dict[int, int]:
    """移除并返回本群全部永久禁言记录 {qq: last_at}。"""
    with _connect() as db:
        rows = db.execute(
            "SELECT qq, last_at FROM mutes WHERE group_id = ?", (group_id,)
        ).fetchall()
        db.execute("DELETE FROM mutes WHERE group_id = ?", (group_id,))
    return {int(qq): int(last_at) for qq, last_at in rows}


def clear(qq: int) -> list[int]:
    """删除这个 QQ 在所有群的永久禁言记录，返回涉及的群。"""
    with _connect() as db:
        rows = db.execute("SELECT group_id FROM mutes WHERE qq = ?", (qq,)).fetchall()
        db.execute("DELETE FROM mutes WHERE qq = ?", (qq,))
    return [int(group_id) for (group_id,) in rows]


async def set_permanent(bot: Bot, group_id: int, qq: int, nickname: str = "") -> bool:
    """禁言 30 天、记录续期时间并后台撤回该人消息；禁言失败返回 False。"""
    if not await ops.mute(bot, group_id, qq, MUTE, force=True):
        return False
    ops.purge(bot, group_id, qq, "永久禁言")
    mark(group_id, qq, int(time.time()))
    log(
        "mute",
        f"{group_id} {qq} 设置永久禁言，禁言 {MUTE} 秒",
        nickname=nickname,
        action=f"禁言{duration(MUTE)}",
        reason="永久禁言，主人手动设置",
    )
    return True


async def renew_due() -> int:
    """给到期的人再禁言 30 天；失败的不更新记录，等下次检查重试。"""
    bots = list(nonebot.get_bots().values())
    if not bots:
        return 0

    async def renew(item) -> int:
        group_id, qq = item
        nickname = await fetch_name(bots[0], group_id, qq)
        for bot in bots:
            if not await ops.mute(bot, group_id, qq, MUTE, force=True):
                continue
            if qq not in permanent(group_id):
                if await ops.unmute(bot, group_id, qq):
                    log(
                        "mute",
                        f"{group_id} {qq} 续期期间记录已解除，已恢复解禁",
                        nickname=nickname,
                        action="解禁",
                        reason="永久禁言续期期间记录已解除，已恢复解禁",
                    )
                else:
                    log(
                        "mute",
                        f"{group_id} {qq} 续期期间记录已解除，补解禁失败",
                        nickname=nickname,
                        action="解禁",
                        reason="永久禁言续期期间记录已解除，补解禁失败",
                    )
                break
            mark(group_id, qq, int(time.time()))
            log(
                "mute",
                f"{group_id} {qq} 永久禁言续期，禁言 {MUTE} 秒",
                nickname=nickname,
                action=f"禁言{duration(MUTE)}",
                reason="永久禁言续期",
            )
            return 1
        else:
            log(
                "mute",
                f"{group_id} {qq} 永久禁言续期失败",
                nickname=nickname,
                action=f"禁言{duration(MUTE)}",
                reason="永久禁言续期失败",
            )
        return 0

    return sum(await run_bounded(due(int(time.time())), renew))


async def reconcile() -> int:
    """对账：在群内却没被禁言的永久禁言者补禁 30 天，覆盖离线漏通知 / 重禁失败。"""
    bots = list(nonebot.get_bots().values())
    if not bots:
        return 0

    async def fix_group(group_id: int) -> int:
        kept = permanent(group_id)
        if not kept:
            return 0
        members = None
        for bot in bots:
            current = await fetch_members(bot, group_id)
            if current:
                members = current
                break
            if current is not None:
                members = current  # 空列表先记下，继续试其它 Bot
        if not members:
            return 0
        names, active = parse_members(members, int(time.time()))

        async def fix(qq: int) -> int:
            nickname = names.get(qq, "") or await fetch_name(bots[0], group_id, qq)
            for bot in bots:
                if not await ops.mute(bot, group_id, qq, MUTE, force=True):
                    continue
                if qq not in permanent(group_id):
                    if await ops.unmute(bot, group_id, qq):
                        log(
                            "mute",
                            f"{group_id} {qq} 对账重禁期间记录已解除，已恢复解禁",
                            nickname=nickname,
                            action="解禁",
                            reason="永久禁言对账重禁期间记录已解除，已恢复解禁",
                        )
                    else:
                        log(
                            "mute",
                            f"{group_id} {qq} 对账重禁期间记录已解除，补解禁失败",
                            nickname=nickname,
                            action="解禁",
                            reason="永久禁言对账重禁期间记录已解除，补解禁失败",
                        )
                    break
                mark(group_id, qq, int(time.time()))
                log(
                    "mute",
                    f"{group_id} {qq} 对账重新禁言 {MUTE} 秒",
                    nickname=nickname,
                    action=f"禁言{duration(MUTE)}",
                    reason="永久禁言对账补禁",
                )
                return 1
            else:
                log(
                    "mute",
                    f"{group_id} {qq} 对账重新禁言失败",
                    nickname=nickname,
                    action=f"禁言{duration(MUTE)}",
                    reason="永久禁言对账补禁失败",
                )
            return 0

        missing = [qq for qq in sorted(kept - set(active)) if qq in names]
        return sum(await run_bounded(missing, fix))

    return sum(await run_bounded(sorted(groups()), fix_group))


async def _loop():
    while True:
        for name, job in (("续期", renew_due), ("对账", reconcile)):
            journal.log("任务", f"永久禁言{name}开始")
            try:
                count = await job()
            except Exception:
                logger.exception(f"永久禁言 {job.__name__} 异常")
                journal.log("错误", f"永久禁言{name}失败")
            else:
                journal.log("任务", f"永久禁言{name}完成：处理 {count} 人")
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
    nickname = ""
    if isinstance(event, GroupMessageEvent):
        if event.get_plaintext().strip() != COMMAND:
            return
        reply = event.reply
        if reply is None:
            await matcher.finish("请回复要永久禁言的人的消息")
            return
        group_id = event.group_id
        target = reply.sender.user_id or 0
        nickname = sender_name(reply.sender)
    elif isinstance(event, PrivateMessageEvent):
        remote = parse_remote(event)
        if remote is None:
            return
        group_id, rest = remote
        matched = PRIVATE_COMMAND.fullmatch(rest)
        if matched is None:
            return
        target = int(matched[1])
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
    nickname = nickname or await fetch_name(bot, group_id, target)
    journal.trigger(event, "永久禁言", f"群 {group_id} QQ {target}")
    if await set_permanent(bot, group_id, target, nickname):
        await matcher.finish(f"已永久禁言 QQ {target}（群 {group_id}），正在撤回其消息")
    await matcher.finish(
        f"永久禁言失败：群 {group_id} QQ {target}，请确认机器人在群内且有管理员权限、目标在群中"
    )


@notice_matcher.handle()
async def _(bot: Bot, event: GroupBanNoticeEvent):
    if not isinstance(event, GroupBanNoticeEvent) or event.sub_type != "lift_ban":
        return
    if event.operator_id == event.self_id or event.user_id not in permanent(event.group_id):
        return
    journal.trigger(
        event,
        "永久禁言被解禁",
        f"群 {event.group_id} QQ {event.user_id} 操作者 {event.operator_id}",
    )
    nickname = await fetch_name(bot, event.group_id, event.user_id)
    if await ops.mute(bot, event.group_id, event.user_id, MUTE, force=True):
        if event.user_id not in permanent(event.group_id):
            if await ops.unmute(bot, event.group_id, event.user_id):
                log(
                    "mute",
                    f"{event.group_id} {event.user_id} 手动解禁重禁期间记录已解除，已恢复解禁",
                    nickname=nickname,
                    action="解禁",
                    reason="手动解禁重禁期间记录已解除，已恢复解禁",
                )
            else:
                log(
                    "mute",
                    f"{event.group_id} {event.user_id} 手动解禁重禁期间记录已解除，补解禁失败",
                    nickname=nickname,
                    action="解禁",
                    reason="手动解禁重禁期间记录已解除，补解禁失败",
                )
            return
        mark(event.group_id, event.user_id, int(time.time()))
        log(
            "mute",
            f"{event.group_id} {event.user_id} 被 {event.operator_id} 手动解禁，重新禁言 {MUTE} 秒",
            nickname=nickname,
            action=f"禁言{duration(MUTE)}",
            reason=f"被 {event.operator_id} 手动解禁后重新禁言",
        )
    else:
        log(
            "mute",
            f"{event.group_id} {event.user_id} 被 {event.operator_id} 手动解禁，重新禁言失败",
            nickname=nickname,
            action=f"禁言{duration(MUTE)}",
            reason=f"被 {event.operator_id} 手动解禁后重新禁言失败",
        )
