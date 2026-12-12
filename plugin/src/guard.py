"""群主 / 管理员免检。"""

from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    GroupUploadNoticeEvent,
)


async def is_admin_or_owner(bot: Bot, event) -> bool:
    """群消息直接看 sender.role；群文件上传通知没有角色字段，需查成员信息。"""
    if isinstance(event, GroupMessageEvent):
        return event.sender.role in ("owner", "admin")
    if isinstance(event, GroupUploadNoticeEvent):
        try:
            info = await bot.get_group_member_info(
                group_id=event.group_id, user_id=event.user_id, no_cache=True
            )
        except Exception:
            return False
        return info.get("role") in ("owner", "admin")
    return False
