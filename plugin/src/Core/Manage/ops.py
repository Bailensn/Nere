"""群管理操作统一入口：撤回、删除群文件、禁言、解禁、踢出、踢黑。

所有功能都走这个类，冷却也只在这里配一次：
撤回 / 删文件 / 解禁不受限；禁言 / 踢出 / 踢黑 按（群, QQ）计 15 秒冷却，同一群里同一个 QQ
冷却内多的直接忽略，不同 QQ、不同群互不影响；永久禁言设置 / 续期 / 手动解禁重禁 / 手动踢出 / 手动踢黑
用 force 完全绕过冷却，既不检查也不占用。

踢出 / 踢黑 / 永久禁言后，后台只遍历目标群的历史，撤回这个人发过的全部消息。

自动踢出 / 踢黑后会再确认目标已离群，并在群里 @ 所有主人。

调接口失败（比如 bot 不是管理员、目标已不在群）只返回 False，不抛异常，事件继续处理。
"""

import asyncio
import time

from nonebot.adapters.onebot.v11 import Bot
from nonebot.log import logger

from plugin.src.Core.Common import guard
from plugin.src.Core.Log import journal
from plugin.src.Core.Log.devlog import log
from plugin.src.Core.Common.workers import WORKERS, run_bounded


def to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class Ops:
    COOLDOWN = 15  # 秒：每个（群, QQ）的禁言 / 踢出 / 踢黑冷却，功能里不用再配
    HISTORY_PAGE = 50  # 每次取多少条群历史
    HISTORY_MAX_PAGES = 200  # 最多往前翻多少页，防止历史数据异常时无限遍历

    def __init__(self):
        self._last: dict[tuple[int, int], float] = {}
        self._tasks: set[asyncio.Task] = set()

    def available(self, group_id: int, qq: int) -> bool:
        """这个（群, QQ）的冷却是否结束；没到就整条忽略（不计数、不调接口）。"""
        return time.monotonic() - self._last.get((group_id, qq), 0.0) >= self.COOLDOWN

    def _take(self, group_id: int, qq: int, force: bool = False) -> bool:
        """force 完全绕过冷却；否则检查并占用（群, QQ）冷却。"""
        if force:
            return True
        if not self.available(group_id, qq):
            return False
        self._last[(group_id, qq)] = time.monotonic()
        return True

    async def recall(self, bot: Bot, message_id: int) -> bool:
        try:
            await bot.delete_msg(message_id=message_id)
        except Exception:
            return False
        return True

    async def recall_many(self, bot: Bot, message_ids: list[int]) -> int:
        """并发撤回，最多 WORKERS 个请求同时进行，返回成功条数。"""
        results = await run_bounded(
            message_ids, lambda message_id: self.recall(bot, message_id), WORKERS
        )
        return sum(results)

    async def recall_file(self, bot: Bot, group_id: int, file_id: str, busid: int) -> bool:
        try:
            await bot.call_api("delete_group_file", group_id=group_id, file_id=file_id, busid=busid)
        except Exception:
            return False
        return True

    async def mute(
        self, bot: Bot, group_id: int, user_id: int, duration: int, *, force: bool = False
    ) -> bool:
        """force=True 用于永久禁言设置 / 续期 / 手动解禁重禁，完全绕过冷却。"""
        if not self._take(group_id, user_id, force):
            return False
        try:
            await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=duration)
        except Exception:
            return False
        return True

    async def unmute(self, bot: Bot, group_id: int, user_id: int) -> bool:
        """解除禁言（duration=0），不受冷却限制。"""
        try:
            await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=0)
        except Exception:
            return False
        return True

    async def kick(
        self, bot: Bot, group_id: int, user_id: int, *, force: bool = False, announce: bool = False
    ) -> bool:
        if not self._take(group_id, user_id, force):
            return False
        try:
            await bot.set_group_kick(group_id=group_id, user_id=user_id, reject_add_request=False)
        except Exception:
            return False
        self.purge(bot, group_id, user_id, "踢出")
        if announce:
            await self._confirm_mention(bot, group_id, user_id, "踢出")
        return True

    async def ban(
        self, bot: Bot, group_id: int, user_id: int, *, force: bool = False, announce: bool = False
    ) -> bool:
        if not self._take(group_id, user_id, force):
            return False
        try:
            await bot.set_group_kick(group_id=group_id, user_id=user_id, reject_add_request=True)
        except Exception:
            return False
        self.purge(bot, group_id, user_id, "踢黑")
        if announce:
            await self._confirm_mention(bot, group_id, user_id, "踢黑")
        return True

    async def _confirm_mention(self, bot: Bot, group_id: int, user_id: int, action: str):
        """确认目标已不在群，再在群里 @ 所有主人。"""
        masters = [str(qq).strip() for qq in guard.MASTERS if str(qq).strip()]
        if not masters:
            return
        try:
            members = await bot.get_group_member_list(group_id=group_id, no_cache=True)
        except TypeError:
            try:
                members = await bot.get_group_member_list(group_id=group_id)
            except Exception:
                return
        except Exception:
            return
        if not isinstance(members, list):
            return
        if any(
            isinstance(member, dict) and to_int(member.get("user_id")) == user_id
            for member in members
        ):
            return
        mentions = " ".join(f"[CQ:at,qq={qq}]" for qq in masters)
        try:
            await bot.send_group_msg(
                group_id=group_id,
                message=f"{mentions} QQ {user_id} 已被{action}本群",
            )
        except Exception as exc:
            logger.warning(f"群 {group_id} @主人 通知发送失败：{exc}")

    def purge(self, bot: Bot, group_id: int, user_id: int, action: str):
        """踢出 / 踢黑 / 永久禁言后在后台撤回这个人在目标群的历史消息，不阻塞事件处理。"""
        task = asyncio.create_task(self._recall_sent(bot, group_id, user_id, action))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _recall_sent(self, bot: Bot, group_id: int, user_id: int, action: str):
        """只从目标群的最新消息往前遍历，撤回该人发过的消息。"""
        recalled = pages = 0
        capped = False
        journal.log("任务", f"群 {group_id} QQ {user_id} 遍历撤回开始（{action}）")
        try:
            seq, seen = 0, set()  # seq 为 0 表示从最新开始
            while pages < self.HISTORY_MAX_PAGES:
                pages += 1
                resp = await bot.call_api(
                    "get_group_msg_history",
                    group_id=group_id,
                    message_seq=seq,
                    count=self.HISTORY_PAGE,
                )
                batch = resp.get("messages") if isinstance(resp, dict) else resp
                batch = [msg for msg in batch or [] if isinstance(msg, dict)]
                if not batch:
                    break
                eligible = []
                for msg in batch:
                    message_id = to_int(msg.get("message_id"))
                    sender = msg.get("sender")
                    sender = sender if isinstance(sender, dict) else {}
                    if (
                        not message_id
                        or message_id in seen
                        or to_int(sender.get("user_id") or msg.get("user_id")) != user_id
                    ):
                        continue
                    seen.add(message_id)
                    eligible.append(message_id)
                if eligible:
                    recalled += await self.recall_many(bot, eligible)
                journal.log(
                    "进度",
                    f"群 {group_id} QQ {user_id} 遍历撤回第 {pages} 页：已撤回 {recalled} 条",
                )
                seqs = [to_int(msg.get("message_seq")) for msg in batch]
                seqs = [s for s in seqs if s]
                nxt = min(seqs) - 1 if seqs else 0  # 下一页取比这一页最旧一条更早的
                if nxt < 1 or (seq and nxt >= seq):  # 翻不到更早的消息就停
                    break
                seq = nxt
            else:
                capped = True
        except Exception as e:
            logger.exception(f"遍历撤回 {group_id} {user_id} 的消息失败")
            log("recall", f"{group_id} {user_id} 遍历撤回失败：{e}")
        extra = "，已达翻页上限" if capped else ""
        log("recall", f"{group_id} {user_id} {action}后遍历撤回 {recalled} 条（翻 {pages} 页{extra}）")


ops = Ops()
