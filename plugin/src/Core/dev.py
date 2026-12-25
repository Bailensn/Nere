"""开发群通知：错误报告、操作日志等统一发到 DEV_GROUP（只支持一个群）。"""

import asyncio
import base64
from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.log import logger

from plugin.src.Core import guard

_warned = False
_names: dict[str, str] = {}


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


def _target(bot, target: int):
    if bot is None:
        bots = nonebot.get_bots()
        bot = next(iter(bots.values()), None)
    if bot is None:
        logger.warning(f"开发群 {target} 通知未发送：没有在线 Bot")
    return bot


async def _bot_name(bot) -> str:
    key = str(getattr(bot, "self_id", ""))
    if key in _names:
        return _names[key]
    try:
        info = await asyncio.wait_for(bot.call_api("get_login_info"), 3)
    except Exception:
        info = None
    name = str((info or {}).get("nickname") or "").strip()
    if name:
        _names[key] = name
        return name
    return "Nere"


async def _upload_group_file(bot, target: int, path: Path) -> bool:
    try:
        await bot.call_api(
            "upload_group_file",
            group_id=target,
            file=str(path),
            name=path.name,
        )
    except Exception as exc:
        logger.warning(f"开发群 {target} 文件发送失败：{exc}")
        return False
    return True


async def notify_dev(
    text: str, *, bot=None, file: Path | None = None, image: bytes | None = None
) -> bool:
    """发文本，或 text 为空时只发图片（可附文件）；未配置、没有 Bot 或发送失败返回 False。"""
    target = dev_group_id()
    if not target:
        return False
    bot = _target(bot, target)
    if bot is None:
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
        return await _upload_group_file(bot, target, file)
    return True


def _segment(part) -> dict:
    if isinstance(part, (bytes, bytearray)):
        return {
            "type": "image",
            "data": {"file": "base64://" + base64.b64encode(bytes(part)).decode()},
        }
    if isinstance(part, Path):
        return {"type": "file", "data": {"file": str(part), "name": part.name}}
    return {"type": "text", "data": {"text": str(part)}}


def _nodes(parts, bot, name: str) -> list[dict]:
    return [
        {
            "type": "node",
            "data": {
                "user_id": str(bot.self_id),
                "nickname": name,
                "content": [_segment(part)],
            },
        }
        for part in parts
    ]


async def _send_forward(bot, target: int, nodes: list[dict]) -> bool:
    try:
        await bot.send_group_forward_msg(group_id=target, messages=nodes)
    except Exception as exc:
        logger.warning(f"开发群 {target} 合并转发发送失败：{exc}")
        return False
    return True


async def notify_dev_forward(parts: list[str | bytes | Path], *, bot=None) -> bool:
    """把多段内容（文本、图片字节或文件）放进一条合并转发发到开发群；失败返回 False。"""
    target = dev_group_id()
    if not target:
        return False
    bot = _target(bot, target)
    if bot is None:
        return False
    name = await _bot_name(bot)
    return await _send_forward(bot, target, _nodes(parts, bot, name))


async def notify_dev_report(text: str, path: Path, *, bot=None) -> bool:
    """错误报告（文本 + zip）放进合并转发；文件塞不进时文本进转发、zip 单独发群文件，不套内层。"""
    target = dev_group_id()
    if not target:
        return False
    bot = _target(bot, target)
    if bot is None:
        return False
    name = await _bot_name(bot)
    if await _send_forward(bot, target, _nodes([text, path], bot, name)):
        return True
    if await _send_forward(bot, target, _nodes([text], bot, name)):
        return await _upload_group_file(bot, target, path)
    return await notify_dev(text, bot=bot, file=path)
