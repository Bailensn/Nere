from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

WORDS = Path(__file__).with_name("BannedWords.txt").read_text("utf-8").split()

# 第 1/2/3 次：30分钟 / 5小时 / 1天；第 4 次踢出（不加黑名单）
BAN_SECONDS = (30 * 60, 5 * 3600, 24 * 3600)
counts: dict[int, int] = {}

matcher = on_message()


def detect(text: str) -> list[str]:
    return [w for w in WORDS if w in text]


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent):
        return
    if not detect(event.get_plaintext()):
        return
    await bot.delete_msg(message_id=event.message_id)
    counts[event.user_id] = counts.get(event.user_id, 0) + 1
    n = counts[event.user_id]
    if n <= 3:
        await bot.set_group_ban(group_id=event.group_id, user_id=event.user_id, duration=BAN_SECONDS[n - 1])
    else:
        await bot.set_group_kick(group_id=event.group_id, user_id=event.user_id, reject_add_request=False)
