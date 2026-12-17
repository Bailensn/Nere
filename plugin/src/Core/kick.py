"""主人私聊发送「在群<群号>踢出<QQ>」或「在群<群号>踢黑<QQ>」时，把指定成员踢出目标群并后台撤回其历史消息。"""

import re

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, PrivateMessageEvent

from plugin.src.Core.guard import is_master
from plugin.src.Core.ops import log, ops

COMMAND = re.compile(r"在群\s*(\d+)\s*(踢出|踢黑)\s*(\d+)")

matcher = on_message()


@matcher.handle()
async def _(bot: Bot, event: PrivateMessageEvent):
    if not isinstance(event, PrivateMessageEvent) or not is_master(event.user_id):
        return
    matched = COMMAND.fullmatch(event.get_plaintext().strip())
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
