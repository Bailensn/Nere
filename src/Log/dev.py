"""开发群通知：错误报告、操作日志等统一发到 DEV_GROUP（只支持一个群）。"""

import asyncio
import base64
from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.log import logger

from src.Common import guard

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


async def _forward(bot, target: int, nodes: list[dict]) -> dict | None:
    try:
        resp = await bot.send_group_forward_msg(group_id=target, messages=nodes)
    except Exception as exc:
        logger.warning(f"开发群 {target} 合并转发发送失败：{exc}")
        return None
    return resp if isinstance(resp, dict) else {}


async def _send_forward(bot, target: int, nodes: list[dict]) -> bool:
    return await _forward(bot, target, nodes) is not None


async def make_nodes(parts, bot) -> list[dict]:
    """把多段内容做成机器人自己的合并转发节点。"""
    return _nodes(parts, bot, await _bot_name(bot))


async def send_dev_forward(parts: list[str | bytes | Path], *, bot=None) -> dict | None:
    """发到开发群的合并转发；未配置或失败返回 None，成功返回接口结果。"""
    target = dev_group_id()
    if not target:
        return None
    bot = _target(bot, target)
    if bot is None:
        return None
    return await _forward(bot, target, await make_nodes(parts, bot))


async def notify_dev_report(text: str, path: Path, *, bot=None) -> bool:
    """错误报告（文本 + zip）直接进合并转发；塞不进时先发到机器人自己私聊，再把这条记录整条转发进开发群并删除。"""
    target = dev_group_id()
    if not target:
        return False
    bot = _target(bot, target)
    if bot is None:
        return False
    name = await _bot_name(bot)
    nodes = _nodes([text, path], bot, name)
    if await _send_forward(bot, target, nodes):
        return True
    # 直接塞不进：同一条合并转发先发到机器人自己的私聊，再把这条记录整条转发到开发群（不套内层）
    refs = []
    try:
        resp = await bot.send_private_forward_msg(user_id=int(bot.self_id), messages=nodes)
        if isinstance(resp, dict):
            refs = [
                str(resp[key])
                for key in ("message_id", "forward_id", "res_id")
                if resp.get(key)
            ]
    except Exception as exc:
        logger.warning(f"错误报告发到机器人私聊失败：{exc}")
    for ref in dict.fromkeys(refs):
        try:
            await bot.call_api("forward_group_single_msg", group_id=target, message_id=ref)
        except Exception as exc:
            logger.warning(f"错误报告从机器人私聊转进开发群失败：{exc}")
            continue
        try:
            # LLBot 的 message_id 是长整型字符串，传 int 会丢精度
            await bot.call_api("delete_msg", message_id=ref)
        except Exception as exc:
            logger.warning(f"删除机器人私聊里的错误报告失败：{exc}")
        return True
    if await _send_forward(bot, target, _nodes([text], bot, name)):
        return await _upload_group_file(bot, target, path)
    return await notify_dev(text, bot=bot, file=path)
