"""开发群日志用昵称：群名片优先，取不到再用 QQ 昵称。"""

from nonebot.adapters.onebot.v11 import Bot

from plugin.src.Core.dev import dev_group_id


def sender_name(sender) -> str:
    if sender is None:
        return ""
    return str(getattr(sender, "card", "") or getattr(sender, "nickname", "") or "").strip()


def event_name(event) -> str:
    return sender_name(getattr(event, "sender", None))


def member_name(member) -> str:
    if not isinstance(member, dict):
        return ""
    return str(member.get("card") or member.get("nickname") or "").strip()


async def fetch_name(bot: Bot, group_id: int, qq: int) -> str:
    """未配置开发群时不请求接口，避免为不发送的日志增加调用。"""
    if not dev_group_id():
        return ""
    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=qq, no_cache=True)
    except TypeError:
        try:
            info = await bot.get_group_member_info(group_id=group_id, user_id=qq)
        except Exception:
            info = None
    except Exception:
        info = None
    name = member_name(info)
    if name:
        return name
    try:
        info = await bot.get_stranger_info(user_id=qq)
    except Exception:
        return ""
    return member_name(info)
