"""主人 / 群主 / 管理员身份判断。"""

from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    GroupUploadNoticeEvent,
)

# 主人 QQ（字符串数组）
MASTERS: list[str] = ["2703095708", "1374456303"]
# 开发群号（字符串，只能填一个；留空不发送）
DEV_GROUP: str = "1025391364"


def is_master(user_id: int) -> bool:
    return str(user_id) in MASTERS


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


async def is_exempt(bot: Bot, event) -> bool:
    """主人 / 群主 / 管理员都免检。"""
    return is_master(event.user_id) or await is_admin_or_owner(bot, event)
