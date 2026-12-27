"""主人私聊可让机器人踢出 / 踢黑指定群的成员，或全群踢黑指定 QQ。

全群踢黑记录保存在 data/global_ban.db；成员重新加群、申请加群（自动拒绝且不写理由），或机器人重连、加入新群时自动拦截 / 补踢。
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
    GroupIncreaseNoticeEvent,
    GroupRequestEvent,
    PrivateMessageEvent,
)
from nonebot.log import logger

from plugin.src.Core.Log import journal
from plugin.src.Core.Common.guard import is_master
from plugin.src.Core.Manage.mute_state import fetch_members
from plugin.src.Core.Common.names import fetch_name, member_name
from plugin.src.Core.Manage.ops import log, ops, to_int
from plugin.src.Core.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[4]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "global_ban.db"

COMMAND = re.compile(r"在群\s*(\d+)\s*(踢出|踢黑)\s*(\d+)")
ALL_BAN = re.compile(r"全群踢黑\s*(\d+)")

matcher = on_message()
notice_matcher = on_notice()
request_matcher = on_notice()
_wake = asyncio.Event()
_task: asyncio.Task | None = None


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB)
    db.execute("CREATE TABLE IF NOT EXISTS bans (qq INTEGER PRIMARY KEY, at INTEGER NOT NULL)")
    return db


def add_ban(qq: int):
    with _connect() as db:
        db.execute(
            "INSERT INTO bans VALUES (?, ?) ON CONFLICT(qq) DO UPDATE SET at = excluded.at",
            (qq, int(time.time())),
        )


def banned() -> set[int]:
    with _connect() as db:
        return {int(qq) for (qq,) in db.execute("SELECT qq FROM bans")}


def is_banned(qq: int) -> bool:
    with _connect() as db:
        return bool(db.execute("SELECT 1 FROM bans WHERE qq = ?", (qq,)).fetchone())


def unban(qq: int) -> bool:
    with _connect() as db:
        return bool(db.execute("DELETE FROM bans WHERE qq = ?", (qq,)).rowcount)


async def group_jobs() -> list[tuple]:
    bots = list(nonebot.get_bots().values())
    seen: set[int] = set()
    jobs = []

    async def list_groups(bot):
        try:
            groups = await bot.call_api("get_group_list")
        except Exception:
            logger.exception("获取群列表失败")
            return []
        return groups if isinstance(groups, list) else []

    for bot, groups in zip(bots, await run_bounded(bots, list_groups)):
        for group in groups:
            group_id = to_int(group.get("group_id")) if isinstance(group, dict) else 0
            if not group_id or group_id in seen:
                continue
            seen.add(group_id)
            jobs.append((bot, group_id))
    return jobs


async def ban_group_members(bot: Bot, group_id: int, targets: set[int]) -> int:
    if not targets:
        return 0
    members = await fetch_members(bot, group_id)
    if not members:
        return 0
    names = {
        to_int(member.get("user_id")): member_name(member) for member in members
    }
    ids = set(names)
    present = sorted(
        qq
        for qq in ids & targets
        if qq > 0 and qq != to_int(bot.self_id) and not is_master(qq)
    )

    async def ban_one(qq: int) -> int:
        nickname = names.get(qq, "")
        if await ops.ban(bot, group_id, qq, force=True, announce=True):
            log(
                "ban",
                f"{group_id} {qq} 黑名单自动补踢",
                nickname=nickname,
                action="踢黑",
                reason="全局黑名单自动补踢",
            )
            return 1
        log(
            "ban",
            f"{group_id} {qq} 黑名单自动补踢失败",
            nickname=nickname,
            action="踢黑",
            reason="全局黑名单自动补踢失败",
        )
        return 0

    return sum(await run_bounded(present, ban_one))


async def reconcile_bans() -> int:
    targets = banned()
    if not targets:
        return 0
    jobs = await group_jobs()
    if not jobs:
        journal.log("任务", "全群踢黑对账：机器人不在任何群")
        return 0
    journal.log("任务", f"全群踢黑对账：黑名单 {len(targets)} 人，{len(jobs)} 个群")
    done = 0

    async def one(job) -> int:
        nonlocal done
        count = await ban_group_members(job[0], job[1], targets)
        done += 1
        journal.log(
            "进度", f"全群踢黑对账 {done}/{len(jobs)}：群 {job[1]} 补踢 {count} 人"
        )
        return count

    return sum(await run_bounded(jobs, one))


@matcher.handle()
async def _(bot: Bot, event: PrivateMessageEvent):
    if not isinstance(event, PrivateMessageEvent) or not is_master(event.user_id):
        return
    text = event.get_plaintext().strip()
    if (all_ban := ALL_BAN.fullmatch(text)) is not None:
        target = int(all_ban[1])
        if target <= 0:
            await matcher.finish("查不到要踢黑的人")
        if target == event.self_id:
            await matcher.finish("不能踢黑机器人自己")
        if is_master(target):
            await matcher.finish("不能踢黑主人")
        add_ban(target)
        journal.trigger(event, "全群踢黑", f"QQ {target}")
        jobs = await group_jobs()
        if not jobs:
            await matcher.finish(f"已记录全群踢黑 QQ {target}，机器人当前不在任何群")
        nickname = await fetch_name(jobs[0][0], jobs[0][1], target)

        async def ban_group(job) -> bool:
            bot, group_id = job
            if await ops.ban(bot, group_id, target, force=True):
                log(
                    "ban",
                    f"{group_id} {target} 主人全群踢黑",
                    nickname=nickname,
                    action="全群踢黑",
                    reason="主人手动",
                )
                return True
            return False

        results = await run_bounded(jobs, ban_group)
        ok = sum(results)
        failed = len(results) - ok
        if failed:
            await matcher.finish(f"全群踢黑 QQ {target}：成功 {ok} 个群，失败 {failed} 个群（已记录）")
        await matcher.finish(f"已全群踢黑 QQ {target}（{ok} 个群），正在撤回其消息")

    matched = COMMAND.fullmatch(text)
    if matched is None:
        return
    group_id, action, target = int(matched[1]), matched[2], int(matched[3])
    if group_id <= 0:
        await matcher.finish("群号无效")
    if target <= 0:
        await matcher.finish(f"查不到要{action}的人")
    if target == event.self_id:
        await matcher.finish(f"不能{action}机器人自己")
    if is_master(target):
        await matcher.finish(f"不能{action}主人")
    journal.trigger(event, "主人操作", f"群 {group_id} {action} QQ {target}")
    nickname = await fetch_name(bot, group_id, target)
    if action == "踢黑":
        done = await ops.ban(bot, group_id, target, force=True)
    else:
        done = await ops.kick(bot, group_id, target, force=True)
    if done:
        log(
            "ban" if action == "踢黑" else "kick",
            f"{group_id} {target} 主人手动{action}",
            nickname=nickname,
            action=action,
            reason="主人手动",
        )
        await matcher.finish(f"已{action} QQ {target}（群 {group_id}），正在撤回其消息")
    await matcher.finish(
        f"{action}失败：群 {group_id} QQ {target}，请确认机器人在群内且有管理员权限、目标在群中"
    )


@notice_matcher.handle()
async def _(bot: Bot, event: GroupIncreaseNoticeEvent):
    if not isinstance(event, GroupIncreaseNoticeEvent):
        return
    if is_master(event.user_id):
        return
    if event.user_id == event.self_id:
        journal.trigger(event, "机器人加入群", "按全局黑名单对账")
        await ban_group_members(bot, event.group_id, banned())
        return
    if not is_banned(event.user_id):
        return
    journal.trigger(event, "黑名单成员加群", "重新踢黑")
    nickname = await fetch_name(bot, event.group_id, event.user_id)
    if await ops.ban(bot, event.group_id, event.user_id, force=True, announce=True):
        log(
            "ban",
            f"{event.group_id} {event.user_id} 黑名单成员加群，重新踢黑",
            nickname=nickname,
            action="踢黑",
            reason="黑名单成员重新加群",
        )
    else:
        log(
            "ban",
            f"{event.group_id} {event.user_id} 黑名单成员加群，重新踢黑失败",
            nickname=nickname,
            action="踢黑",
            reason="黑名单成员重新加群失败",
        )


@request_matcher.handle()
async def _(bot: Bot, event: GroupRequestEvent):
    if not isinstance(event, GroupRequestEvent) or event.sub_type != "add":
        return
    if is_master(event.user_id) or not is_banned(event.user_id):
        return
    journal.trigger(event, "黑名单加群申请", "拒绝")
    nickname = await fetch_name(bot, event.group_id, event.user_id)
    try:
        await bot.call_api(
            "set_group_add_request",
            flag=event.flag,
            sub_type=event.sub_type,
            approve=False,
        )
        log(
            "ban",
            f"{event.group_id} {event.user_id} 黑名单成员申请加群，已拒绝",
            nickname=nickname,
            action="拒绝加群申请",
            reason="全局黑名单",
        )
    except Exception:
        logger.exception(f"拒绝 {event.group_id} {event.user_id} 加群失败")


async def _reconcile_loop():
    while True:
        await _wake.wait()
        _wake.clear()
        journal.log("任务", "全群踢黑对账开始")
        try:
            count = await reconcile_bans()
        except Exception:
            logger.exception("全群踢黑对账失败")
            journal.log("错误", "全群踢黑对账失败")
        else:
            journal.log("任务", f"全群踢黑对账完成：补踢 {count} 人")


driver = get_driver()


@driver.on_startup
async def _start():
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_reconcile_loop())
        _wake.set()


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
