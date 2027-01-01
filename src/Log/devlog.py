"""统一日志：写 log/<kind>.log；非撤回日志存进档案并通知开发群（合并转发）。"""

import asyncio
from datetime import datetime
from pathlib import Path

import nonebot
from nonebot.log import logger

from src.Records import archive
from src.Log import journal
from src.Log.dev import dev_group_id, notify_dev, send_dev_forward

LOG = Path(__file__).resolve().parents[2] / "log"
LOG.mkdir(exist_ok=True)

KINDS = {"recall": "撤回", "kick": "踢出", "ban": "黑名单", "mute": "禁言"}
CAPTURE_TIMEOUT = 10  # 秒：渲染原消息截图最多等多久，超时只发文本
_shot_warned = False


def duration(seconds: int) -> str:
    for unit, size in (("天", 86400), ("小时", 3600), ("分钟", 60)):
        if seconds < size:
            continue
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
        tenths, rest = divmod(seconds * 10, size)
        if rest == 0:
            return f"{tenths // 10}.{tenths % 10}{unit}"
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


def _content(source) -> str:
    getter = getattr(source, "get_plaintext", None)
    return str(getter() or "") if callable(getter) else ""


async def _parts(line: str, source, bot) -> list[str | bytes]:
    """日志字段、原始消息文本、聊天截图和原图；没有原始消息时只有字段。"""
    global _shot_warned
    parts: list[str | bytes] = [line]
    content = _content(source)
    if content.strip():
        parts.append(f"内容:\n{content}")
    if source is not None and bot is not None:
        try:
            from src.Common import shot

            result = await asyncio.wait_for(shot.capture(bot, source), CAPTURE_TIMEOUT)
        except Exception as exc:
            if not _shot_warned:
                _shot_warned = True
                logger.warning(f"日志截图生成失败：{exc}")
            result = None
        if result:
            image, originals = result
            parts += [image, *originals]  # 聊天记录截图在前，原消息里的原图按顺序在后
        elif not _shot_warned:
            _shot_warned = True
            logger.warning("日志截图不可用，只发文本日志")
    return parts


async def _send(parts: list, bot):
    resp = await send_dev_forward(parts, bot=bot)
    if resp is not None:
        return resp
    # 合并转发发不出去时退回文本 + 图片分开
    await notify_dev(parts[0], bot=bot)
    for part in parts[1:]:
        if isinstance(part, str):
            await notify_dev(part, bot=bot)
        else:
            await notify_dev("", bot=bot, image=part)
    return None


async def _export(kind: str, when: datetime, text: str, line: str, source, bot):
    parts = await _parts(line, source, bot)
    dev = await _send(parts, bot) if dev_group_id() else None
    await archive.add(bot, text, parts, kind, int(when.timestamp()), dev=dev)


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
    journal.log("操作", f"{KINDS.get(kind, kind)} {text}")
    if kind == "recall":
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    line = _block(now, kind, text, nickname, action, reason, counter)
    loop.create_task(_export(kind, now, text, line, source, _bot_for(source)))
