"""开发群通知：错误报告、操作日志等统一发到 DEV_GROUP（只支持一个群）。"""

from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.log import logger

from plugin.src.Core import guard

_warned = False


def dev_group_id() -> int:
    """只接受一个纯数字群号；留空或格式不对返回 0。"""
    global _warned
    text = str(guard.DEV_GROUP or "").strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    if text and not _warned:
        _warned = True
        logger.warning(f"DEV_GROUP 只能填写一个群号，已忽略：{text!r}")
    return 0


async def notify_dev(
    text: str, *, bot=None, file: Path | None = None, image: bytes | None = None
) -> bool:
    """发文本，或 text 为空时只发图片（可附文件）；未配置、没有 Bot 或发送失败返回 False。"""
    target = dev_group_id()
    if not target:
        return False
    if bot is None:
        bots = nonebot.get_bots()
        bot = next(iter(bots.values()), None)
    if bot is None:
        logger.warning(f"开发群 {target} 通知未发送：没有在线 Bot")
        return False
    try:
        if image and text:
            message = MessageSegment.text(text) + MessageSegment.image(image)
        elif image:
            message = MessageSegment.image(image)
        else:
            message = text
        await bot.send_group_msg(group_id=target, message=message)
    except Exception as exc:
        logger.warning(f"开发群 {target} 通知发送失败：{exc}")
        return False
    if file is not None:
        try:
            await bot.call_api(
                "upload_group_file",
                group_id=target,
                file=str(file),
                name=file.name,
            )
        except Exception as exc:
            logger.warning(f"开发群 {target} 文件发送失败：{exc}")
    return True
