"""群禁言管理：查看禁言列表、解禁指定 QQ、全部解禁。

正常禁言读强制刷新后的群成员列表 shut_up_timestamp，永久禁言读 permanent_mute 的记录；
列表以合并转发发到本群，解禁时间精确到分钟，永久禁言显示「永久禁言」。
群内仅主人和本群群主 / 管理员可用；主人私聊「在群<群号><指令>」操作指定群时，列表发到私聊。
"""

import re
import time
from datetime import datetime

from nonebot import on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    PrivateMessageEvent,
)

from plugin.src.Core.Log import journal
from plugin.src.Core.Common.forward import send_forward
from plugin.src.Core.Common.guard import is_admin_or_owner, is_master
from plugin.src.Core.Manage.mute_state import fetch_members, parse_members
from plugin.src.Core.Common.names import fetch_name
from plugin.src.Core.Manage.ops import log, ops
from plugin.src.Core.Manage.permanent_mute import mark, permanent, take, take_group
from plugin.src.Core.Common.remote import parse_remote
from plugin.src.Core.Common.workers import run_bounded

COMMAND = "查看禁言列表"
UNMUTE = re.compile(r"解禁\s*(\d+)")
UNMUTE_ALL = "全部解禁"
DATE = "%Y-%m-%d %H:%M"

matcher = on_message()


def _node(qq: int, name: str, until: str) -> dict:
    return {
        "type": "node",
        "data": {
            "user_id": str(qq),
            "nickname": name or str(qq),
            "content": [{"type": "text", "data": {"text": f"QQ:{qq}\n解禁时间:{until}"}}],
        },
    }


async def list_mutes(bot: Bot, group_id: int, target: int | None = None) -> str | None:
    """把禁言列表以合并转发发到群里；target 给定时发到该 QQ 私聊。无禁言或取成员失败时返回提示文本。"""
    members = await fetch_members(bot, group_id)
    if members is None:
        return "获取群成员列表失败"
    now = int(time.time())
    names, active = parse_members(members, now)
    kept = permanent(group_id)
    entries = [
        (qq, names.get(qq, ""), datetime.fromtimestamp(until).strftime(DATE))
        for qq, until in sorted(active.items(), key=lambda kv: (kv[1], kv[0]))
        if qq not in kept
    ]
    entries += [(qq, names.get(qq, ""), "永久禁言") for qq in sorted(kept)]
    if not entries:
        return "本群当前没有禁言"
    await send_forward(
        bot,
        group_id if target is None else target,
        [_node(*entry) for entry in entries],
        private=target is not None,
    )
    return None


async def _name(bot: Bot, group_id: int, qq: int, names: dict[int, str]) -> str:
    return names.get(qq, "") or await fetch_name(bot, group_id, qq)


async def unmute_one(bot: Bot, group_id: int, qq: int) -> str:
    if qq <= 0:
        return "QQ 无效"
    members = await fetch_members(bot, group_id)
    if members is None:
        return "获取群成员列表失败"
    names, active = parse_members(members, int(time.time()))
    saved = take(group_id, qq)
    if qq not in active and saved is None:
        return f"QQ {qq} 当前未被禁言"
    name = await _name(bot, group_id, qq, names)
    if qq not in names:
        await ops.unmute(bot, group_id, qq)  # 成员列表可能不全：尽力解禁，失败也不报错
        log(
            "mute",
            f"{group_id} {qq} 解除永久禁言（当前未禁言）",
            nickname=name,
            action="解除永久禁言",
            reason="当前未禁言",
        )
        return f"已解除 QQ {qq} 的永久禁言（当前未被禁言）"
    if not await ops.unmute(bot, group_id, qq):
        if saved is not None:
            mark(group_id, qq, saved)
        log(
            "mute",
            f"{group_id} {qq} 解禁失败",
            nickname=name,
            action="解禁",
            reason="手动解禁失败",
        )
        return f"解禁失败：QQ {qq}，请确认机器人在群内且有管理员权限"
    suffix = "，并取消永久禁言" if saved is not None else ""
    log(
        "mute",
        f"{group_id} {qq} 解禁{suffix}",
        nickname=name,
        action="解禁",
        reason="手动解禁" + suffix,
    )
    return f"已解禁 QQ {qq}{suffix}"


async def unmute_all(bot: Bot, group_id: int) -> str:
    members = await fetch_members(bot, group_id)
    if members is None:
        return "获取群成员列表失败"
    names, active = parse_members(members, int(time.time()))
    saved = take_group(group_id)
    targets = sorted(set(active) | set(saved))
    if not targets:
        return "本群当前没有禁言"

    async def unmute(qq: int) -> bool:
        name = await _name(bot, group_id, qq, names)
        if qq in names:
            if await ops.unmute(bot, group_id, qq):
                suffix = "，取消永久禁言" if qq in saved else ""
                log(
                    "mute",
                    f"{group_id} {qq} 解禁{suffix}",
                    nickname=name,
                    action="解禁",
                    reason="手动解禁" + suffix,
                )
                return True
            if qq in saved:
                mark(group_id, qq, saved[qq])
            log(
                "mute",
                f"{group_id} {qq} 解禁失败",
                nickname=name,
                action="解禁",
                reason="手动解禁失败",
            )
            return False
        await ops.unmute(bot, group_id, qq)  # 成员列表可能不全：尽力解禁
        log(
            "mute",
            f"{group_id} {qq} 解除永久禁言（当前未禁言）",
            nickname=name,
            action="解除永久禁言",
            reason="当前未禁言",
        )
        return True

    results = await run_bounded(targets, unmute)
    failed = [qq for qq, ok in zip(targets, results) if not ok]
    if failed:
        return (
            f"已解禁 {len(targets) - len(failed)} 人，失败 {len(failed)} 人："
            f"{'、'.join(map(str, failed))}"
        )
    return f"已全部解禁（{len(targets)} 人）"


async def _dispatch(
    bot: Bot, group_id: int, text: str, target: int | None = None
) -> str | None:
    """执行指令，返回要回复的文本；列表已发出或非本模块指令时返回 None。"""
    matched = UNMUTE.fullmatch(text)
    if group_id <= 0 and (text in (COMMAND, UNMUTE_ALL) or matched is not None):
        return "群号无效"
    if text == COMMAND:
        return await list_mutes(bot, group_id, target)
    if text == UNMUTE_ALL:
        return await unmute_all(bot, group_id)
    if matched is not None:
        return await unmute_one(bot, group_id, int(matched[1]))
    return None


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent):
        return
    if not (is_master(event.user_id) or await is_admin_or_owner(bot, event)):
        return
    text = event.get_plaintext().strip()
    if text in (COMMAND, UNMUTE_ALL) or UNMUTE.fullmatch(text):
        journal.trigger(event, "禁言管理", text)
    result = await _dispatch(bot, event.group_id, text)
    if result is not None:
        await matcher.finish(result)


@matcher.handle()
async def _(bot: Bot, event: PrivateMessageEvent):
    remote = parse_remote(event)
    if remote is None:
        return
    group_id, text = remote
    if text in (COMMAND, UNMUTE_ALL) or UNMUTE.fullmatch(text):
        journal.trigger(event, "禁言管理", f"群 {group_id} {text}")
    result = await _dispatch(bot, group_id, text, event.user_id)
    if result is not None:
        await matcher.finish(result)
