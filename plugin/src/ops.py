"""群管理操作统一入口：撤回、删除群文件、禁言、踢出、踢黑。

所有功能都走这个类，冷却也只在这里配一次：
撤回 / 删文件不受限；禁言 / 踢出 / 踢黑 按 QQ 计 15 秒冷却，同一个 QQ 冷却内多的直接忽略，
不同 QQ 互不影响（多人同时违规都要处理）。
"""

import time

from nonebot.adapters.onebot.v11 import Bot


class Ops:
    COOLDOWN = 15  # 秒：每个 QQ 的禁言 / 踢出 / 踢黑冷却，功能里不用再配

    def __init__(self):
        self._last: dict[int, float] = {}

    def available(self, qq: int) -> bool:
        """这个 QQ 的冷却是否结束；没到就整条忽略（不计数、不调接口）。"""
        return time.monotonic() - self._last.get(qq, 0.0) >= self.COOLDOWN

    def _take(self, qq: int) -> bool:
        if not self.available(qq):
            return False
        self._last[qq] = time.monotonic()
        return True

    async def recall(self, bot: Bot, message_id: int):
        await bot.delete_msg(message_id=message_id)

    async def recall_file(self, bot: Bot, group_id: int, file_id: str, busid: int) -> bool:
        try:
            await bot.call_api("delete_group_file", group_id=group_id, file_id=file_id, busid=busid)
        except Exception:
            return False
        return True

    async def mute(self, bot: Bot, group_id: int, user_id: int, duration: int) -> bool:
        if not self._take(user_id):
            return False
        await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=duration)
        return True

    async def kick(self, bot: Bot, group_id: int, user_id: int) -> bool:
        if not self._take(user_id):
            return False
        await bot.set_group_kick(group_id=group_id, user_id=user_id, reject_add_request=False)
        return True

    async def ban(self, bot: Bot, group_id: int, user_id: int) -> bool:
        if not self._take(user_id):
            return False
        await bot.set_group_kick(group_id=group_id, user_id=user_id, reject_add_request=True)
        return True


ops = Ops()
