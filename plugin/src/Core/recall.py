"""撤回消息：仅主人发送「撤回N」，撤回等级低于机器人的成员共 N 条消息；
回复某人时只撤回该人的 N 条；私聊可发送「在群<群号>撤回<N> [QQ]」操作指定群，
带 QQ 时只撤回该 QQ。主人自身群等级不影响，机器人需要群管理员权限。"""

import re

from nonebot import on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    MessageEvent,
    PrivateMessageEvent,
)

from plugin.src.Core.guard import is_master
from plugin.src.Core.mute_state import fetch_members
from plugin.src.Core.names import event_name, fetch_name
from plugin.src.Core.ops import log, ops, to_int
from plugin.src.Core.remote import parse_remote
from plugin.src.Core.workers import WORKERS

COMMAND = re.compile(r"撤回\s*(\d+)")
PRIVATE_COMMAND = re.compile(r"撤回\s*(\d+)(?:\s+(\d+))?")
RANK = {"member": 1, "admin": 2, "owner": 3}
PAGE = 50
MAX_PAGES = 200

matcher = on_message()


def _rank(role) -> int:
    return RANK.get(role, 0) if isinstance(role, str) else 0


async def _roles(bot: Bot, group_id: int) -> dict[int, str]:
    roles = {}
    for member in await fetch_members(bot, group_id) or []:
        qq, role = to_int(member.get("user_id")), member.get("role")
        if qq > 0 and isinstance(role, str):
            roles[qq] = role
    return roles


async def _member_role(bot: Bot, group_id: int, qq: int) -> str | None:
    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=qq, no_cache=True)
    except TypeError:
        try:
            info = await bot.get_group_member_info(group_id=group_id, user_id=qq)
        except Exception:
            return None
    except Exception:
        return None
    return info.get("role") if isinstance(info, dict) else None


async def recall_messages(
    bot: Bot,
    event: MessageEvent,
    group_id: int,
    count: int,
    target: int | None = None,
) -> str:
    """按机器人等级撤回 count 条消息；群聊回复某人或 target 指定时只撤回该 QQ。"""
    if count <= 0:
        return "撤回数量需大于 0"
    roles = await _roles(bot, group_id)
    bot_role = roles.get(event.self_id) or await _member_role(bot, group_id, event.self_id)
    if _rank(bot_role) < 2:
        return "撤回失败：请确认机器人在群内且有管理员权限"
    limit_rank = _rank(bot_role)

    reply = getattr(event, "reply", None) if isinstance(event, GroupMessageEvent) else None
    reply_role = None
    if reply is not None:
        target = to_int(reply.sender.user_id)
        reply_role = getattr(reply.sender, "role", None)
    if target is not None:
        if target <= 0:
            return "查不到要撤回的人"
        if target == event.self_id:
            return "不能撤回机器人自己"
        if is_master(target):
            return "不能撤回主人"
        role = roles.get(target) or reply_role
        if not role:
            role = await _member_role(bot, group_id, target)
        if _rank(role) == 0:
            return "查不到要撤回的人"
        if _rank(role) >= limit_rank:
            return "只能撤回等级更低的成员的消息"

    skip_id = event.message_id if isinstance(event, GroupMessageEvent) else 0
    nickname = event_name(event) or await fetch_name(bot, group_id, event.user_id)
    recalled = failed = pages = 0
    capped = False
    seen: set[int] = set()
    try:
        seq = 0
        while pages < MAX_PAGES and recalled < count:
            pages += 1
            resp = await bot.call_api(
                "get_group_msg_history",
                group_id=group_id,
                message_seq=seq,
                count=PAGE,
            )
            batch = resp.get("messages") if isinstance(resp, dict) else resp
            batch = [msg for msg in batch or [] if isinstance(msg, dict)]
            if not batch:
                break
            batch.sort(
                key=lambda msg: to_int(msg.get("message_seq") or msg.get("message_id")),
                reverse=True,
            )
            candidates = []
            for msg in batch:
                message_id = to_int(msg.get("message_id"))
                sender = msg.get("sender")
                sender = sender if isinstance(sender, dict) else {}
                qq = to_int(sender.get("user_id") or msg.get("user_id"))
                if (
                    not message_id
                    or message_id in seen
                    or message_id == skip_id
                    or qq <= 0
                    or qq == event.self_id
                ):
                    continue
                seen.add(message_id)
                if target is not None:
                    if qq != target:
                        continue
                else:
                    if qq == event.user_id or is_master(qq):
                        continue
                    role = roles.get(qq) or sender.get("role")
                    if _rank(role) >= limit_rank:
                        continue
                candidates.append(message_id)
            index = 0
            while index < len(candidates) and recalled < count:
                size = min(count - recalled, WORKERS)
                batch_ids = candidates[index : index + size]
                index += len(batch_ids)
                ok = await ops.recall_many(bot, batch_ids)
                recalled += ok
                failed += len(batch_ids) - ok
            if recalled >= count:
                break
            seqs = [to_int(msg.get("message_seq")) for msg in batch]
            seqs = [s for s in seqs if s]
            nxt = min(seqs) - 1 if seqs else 0
            if nxt < 1 or (seq and nxt >= seq):
                break
            seq = nxt
        else:
            capped = recalled < count
    except Exception as e:
        log(
            "recall",
            f"{group_id} {event.user_id} 批量撤回失败：{e}",
            nickname=nickname,
            action="批量撤回消息",
            reason=f"主人手动，失败：{e}",
        )
        return f"撤回失败：获取群历史消息失败（已撤回 {recalled} 条）"

    log(
        "recall",
        f"{group_id} {event.user_id} 批量撤回 {recalled}/{count} 条"
        + (f"（指定 QQ {target}）" if target else "")
        + (f"（失败 {failed} 条）" if failed else "")
        + (f"（翻 {pages} 页）" if pages else ""),
        nickname=nickname,
        action=f"批量撤回消息 {recalled}/{count} 条",
        reason="主人手动"
        + (f"，指定 QQ {target}" if target else "")
        + (f"，失败 {failed} 条" if failed else "")
        + (f"，翻 {pages} 页" if pages else ""),
    )
    text = f"已撤回 {recalled} 条消息"
    if failed:
        text += f"，失败 {failed} 条"
    if recalled < count:
        text += "（已达翻页上限）" if capped else "（符合条件的消息不足）"
    return text


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or not is_master(event.user_id):
        return
    matched = COMMAND.fullmatch(event.get_plaintext().strip())
    if matched is None:
        return
    await matcher.finish(
        await recall_messages(bot, event, event.group_id, int(matched[1]))
    )


@matcher.handle()
async def _(bot: Bot, event: PrivateMessageEvent):
    remote = parse_remote(event)
    if remote is None:
        return
    group_id, text = remote
    matched = PRIVATE_COMMAND.fullmatch(text)
    if matched is None:
        return
    if group_id <= 0:
        await matcher.finish("群号无效")
    target = int(matched[2]) if matched[2] is not None else None
    await matcher.finish(
        await recall_messages(bot, event, group_id, int(matched[1]), target)
    )
