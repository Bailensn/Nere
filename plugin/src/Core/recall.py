"""撤回消息：仅主人发送「撤回N」，撤回等级低于机器人的成员共 N 条消息；
回复某人时只撤回该人的 N 条。主人自身群等级不影响，机器人需要群管理员权限。"""

import re

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.Core.guard import is_master
from plugin.src.Core.mute_state import fetch_members
from plugin.src.Core.ops import log, ops, to_int
from plugin.src.Core.workers import WORKERS

COMMAND = re.compile(r"撤回\s*(\d+)")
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


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or not is_master(event.user_id):
        return
    matched = COMMAND.fullmatch(event.get_plaintext().strip())
    if matched is None:
        return
    count = int(matched[1])
    if count <= 0:
        await matcher.finish("撤回数量需大于 0")
        return
    roles = await _roles(bot, event.group_id)
    bot_role = roles.get(event.self_id) or await _member_role(bot, event.group_id, event.self_id)
    if _rank(bot_role) < 2:
        await matcher.finish("撤回失败：请确认机器人在群内且有管理员权限")
        return
    limit_rank = _rank(bot_role)

    reply = event.reply
    target = to_int(reply.sender.user_id) if reply is not None else 0
    if reply is not None:
        if target <= 0:
            await matcher.finish("查不到要撤回的人")
            return
        if target == event.self_id:
            await matcher.finish("不能撤回机器人自己")
            return
        if is_master(target):
            await matcher.finish("不能撤回主人")
            return
        role = roles.get(target) or getattr(reply.sender, "role", None)
        if not role:
            role = await _member_role(bot, event.group_id, target)
        if _rank(role) == 0:
            await matcher.finish("查不到要撤回的人")
            return
        if _rank(role) >= limit_rank:
            await matcher.finish("只能撤回等级更低的成员的消息")
            return

    recalled = failed = pages = 0
    capped = False
    seen: set[int] = set()
    try:
        seq = 0
        while pages < MAX_PAGES and recalled < count:
            pages += 1
            resp = await bot.call_api(
                "get_group_msg_history",
                group_id=event.group_id,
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
                    or message_id == event.message_id
                    or qq <= 0
                    or qq == event.self_id
                ):
                    continue
                seen.add(message_id)
                if reply is not None:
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
        log("recall", f"{event.group_id} {event.user_id} 批量撤回失败：{e}")
        await matcher.finish(f"撤回失败：获取群历史消息失败（已撤回 {recalled} 条）")

    log(
        "recall",
        f"{event.group_id} {event.user_id} 批量撤回 {recalled}/{count} 条"
        + (f"（指定 QQ {target}）" if target else "")
        + (f"（失败 {failed} 条）" if failed else "")
        + (f"（翻 {pages} 页）" if pages else ""),
    )
    text = f"已撤回 {recalled} 条消息"
    if failed:
        text += f"，失败 {failed} 条"
    if recalled < count:
        text += "（已达翻页上限）" if capped else "（符合条件的消息不足）"
    await matcher.finish(text)
