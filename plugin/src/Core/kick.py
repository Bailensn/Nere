"""主人私聊可让机器人踢出 / 踢黑指定群的成员，或全群踢黑指定 QQ。"""

import re

import nonebot
from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, PrivateMessageEvent
from nonebot.log import logger

from plugin.src.Core.guard import is_master
from plugin.src.Core.ops import log, ops, to_int
from plugin.src.Core.workers import run_bounded

COMMAND = re.compile(r"在群\s*(\d+)\s*(踢出|踢黑)\s*(\d+)")
ALL_BAN = re.compile(r"全群踢黑\s*(\d+)")

matcher = on_message()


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
        jobs = await group_jobs()
        if not jobs:
            await matcher.finish("机器人当前不在任何群")

        async def ban_group(job) -> bool:
            bot, group_id = job
            if await ops.ban(bot, group_id, target, force=True):
                log("ban", f"{group_id} {target} 主人全群踢黑")
                return True
            return False

        results = await run_bounded(jobs, ban_group)
        ok = sum(results)
        failed = len(results) - ok
        if failed:
            await matcher.finish(f"全群踢黑 QQ {target}：成功 {ok} 个群，失败 {failed} 个群")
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
    if action == "踢黑":
        done = await ops.ban(bot, group_id, target, force=True)
    else:
        done = await ops.kick(bot, group_id, target, force=True)
    if done:
        log("ban" if action == "踢黑" else "kick", f"{group_id} {target} 主人手动{action}")
        await matcher.finish(f"已{action} QQ {target}（群 {group_id}），正在撤回其消息")
    await matcher.finish(
        f"{action}失败：群 {group_id} QQ {target}，请确认机器人在群内且有管理员权限、目标在群中"
    )
