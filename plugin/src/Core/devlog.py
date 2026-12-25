"""统一日志：写 log/<kind>.log；撤回日志只写文件，其他通知开发群并可附原消息截图。"""

import asyncio
from datetime import datetime
from pathlib import Path

import nonebot
from nonebot.log import logger

from plugin.src.Core.dev import dev_group_id, notify_dev

LOG = Path(__file__).resolve().parents[3] / "log"
LOG.mkdir(exist_ok=True)

KINDS = {"recall": "撤回", "kick": "踢出", "ban": "黑名单", "mute": "禁言"}
CAPTURE_TIMEOUT = 10  # 秒：渲染原消息截图最多等多久，超时只发文本
_shot_warned = False


def duration(seconds: int) -> str:
    for unit, size in (("天", 86400), ("小时", 3600), ("分钟", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}秒"


def _block(
    when: datetime,
    kind: str,
    text: str,
    nickname: str = "",
    action: str = "",
    reason: str = "",
    counter: int | None = None,
) -> str:
    group, _, rest = text.partition(" ")
    qq, _, body = rest.partition(" ")
    if not (group.isdigit() and qq.isdigit() and body):
        group = qq = ""
        body = text
    lines = [
        f"昵称: {nickname.strip() or '未知'}",
        f"QQ: {qq or '未知'}",
        f"群: {group or '未知'}",
        f"操作: {action or KINDS.get(kind, kind)}",
        f"时间: {when:%Y-%m-%d %H:%M}",
    ]
    if counter is not None:
        lines.append(f"当前计数器: {'无' if counter == 0 else counter}")
    lines.append(f"原因: {' '.join((reason or body or '无').splitlines())}")
    return "\n".join(lines)


def _bot_for(source):
    bots = nonebot.get_bots()
    return bots.get(str(getattr(source, "self_id", ""))) or next(iter(bots.values()), None)


async def _send(line: str, source, bot):
    global _shot_warned
    if not await notify_dev(line, bot=bot):
        return
    if source is None or bot is None:
        return
    try:
        from plugin.src.Core import shot

        result = await asyncio.wait_for(shot.capture(bot, source), CAPTURE_TIMEOUT)
    except Exception as exc:
        if not _shot_warned:
            _shot_warned = True
            logger.warning(f"开发群日志截图生成失败：{exc}")
        return
    if not result:
        if not _shot_warned:
            _shot_warned = True
            logger.warning("开发群日志截图不可用，已只发文本")
        return
    image, originals = result
    # 先发聊天记录截图，再按原顺序把原消息里的图片原图发出去
    for picture in (image, *originals):
        await notify_dev("", bot=bot, image=picture)


def log(
    kind: str,
    text: str,
    *,
    nickname: str = "",
    action: str = "",
    reason: str = "",
    counter: int | None = None,
    source=None,
):
    now = datetime.now()
    with (LOG / f"{kind}.log").open("a", encoding="utf-8") as f:
        f.write(f"{now:%Y-%m-%d %H:%M:%S} {text}\n")
    if kind == "recall" or not dev_group_id():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    line = _block(now, kind, text, nickname, action, reason, counter)
    bot = _bot_for(source) if source is not None else None
    loop.create_task(_send(line, source, bot))
