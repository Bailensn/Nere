"""读取群成员当前禁言状态：成员列表必须绕过缓存，正常禁言看 shut_up_timestamp。"""

from nonebot.adapters.onebot.v11 import Bot

from plugin.src.Core.Manage.ops import to_int


def _timestamp(value) -> int:
    """兼容秒级 / 毫秒级时间戳。"""
    stamp = to_int(value)
    return stamp // 1000 if stamp >= 10**12 else stamp


def parse_members(members: list[dict], now: int):
    names: dict[int, str] = {}
    active: dict[int, int] = {}
    for member in members:
        qq = to_int(member.get("user_id"))
        if qq <= 0:
            continue
        names[qq] = str(member.get("card") or member.get("nickname") or "").strip()
        until = _timestamp(member.get("shut_up_timestamp"))
        if until > now:
            active[qq] = until
    return names, active


async def fetch_members(bot: Bot, group_id: int) -> list[dict] | None:
    """强制读取最新群成员列表；失败返回 None。"""
    try:
        result = await bot.get_group_member_list(group_id=group_id, no_cache=True)
    except TypeError:  # 兼容不接受 no_cache 的极简实现
        try:
            result = await bot.get_group_member_list(group_id=group_id)
        except Exception:
            return None
    except Exception:
        return None
    if not isinstance(result, list):
        return None
    return [member for member in result if isinstance(member, dict)]
