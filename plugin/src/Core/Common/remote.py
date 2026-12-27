"""主人私聊「在群<群号><指令>」的统一解析。"""

import re

from nonebot.adapters.onebot.v11 import PrivateMessageEvent

from plugin.src.Core.Common.guard import is_master

PREFIX = re.compile(r"在群\s*(\d+)\s*(.*)", re.S)


def parse_remote(event) -> tuple[int, str] | None:
    """私聊主人发来的「在群<群号><指令>」返回（群号, 指令），否则返回 None。"""
    if not isinstance(event, PrivateMessageEvent) or not is_master(event.user_id):
        return None
    matched = PREFIX.fullmatch(event.get_plaintext().strip())
    if matched is None:
        return None
    return int(matched[1]), matched[2].strip()
