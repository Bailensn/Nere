"""主人发送「查名片」并回复消息时，把发送者的名片发出去；私聊可发送「在群<群号>查名片」。

普通消息和合并转发节点都用推荐联系人卡片；QQ 不可靠时按昵称从本群成员里补，
补不到才退回「昵称 + QQ 未知」的文本。同一个人只发一次名片，
嵌套转发同样递归重建：先单独发到机器人自己的私聊，再用它的消息 id 引用到外层节点。
同一层里转发节点排在卡片前面，像文件管理器里的文件夹和文件。
"""

import asyncio
import json
import zipfile
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    MessageEvent,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.log import logger

from plugin.src.Core.Log import journal
from plugin.src.Core.Common.forward import normalize
from plugin.src.Core.Common.guard import is_master
from plugin.src.Core.Common.remote import parse_remote
from plugin.src.Core.Common.workers import run_bounded

COMMAND = "查名片"
DEBUG = "查名片调试"
MAX_DEPTH = 8  # 嵌套转发最多展开几层，再深就改发该节点发送者的名片
ANON_QQ = 1094950020  # QQ 匿名合并转发的占位号
ROOT = Path(__file__).resolve().parents[4]
DEBUG_DIR = ROOT / "log" / "forward_debug"
DEBUG_LIMIT = 50 * 1024  # JSON 超过 50KB 就分段打包

matcher = on_message()


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _node(qq: int, name: str, content: list[dict]) -> dict:
    return {
        "type": "node",
        "data": {
            "user_id": str(qq),
            "nickname": name or str(qq),
            "content": content,
        },
    }


def _text(qq: int, name: str) -> str:
    return f"昵称：{name or '未知'}\nQQ：{qq or '未知'}"


def _card(qq: int, name: str, sender: int) -> dict:
    if qq > 0:
        return _node(
            qq, name, [{"type": "contact", "data": {"type": "qq", "id": str(qq)}}]
        )
    return _node(sender, name, [{"type": "text", "data": {"text": _text(qq, name)}}])


def _folder(qq: int, name: str, forward_id: str) -> dict:
    return _node(qq, name, [{"type": "forward", "data": {"id": forward_id}}])


async def _fetch(bot: Bot, data: dict) -> list:
    """取一条合并转发的节点；优先用入参里现成的 content。"""
    nodes = data.get("content")
    if not nodes:
        forward_id = str(data.get("id") or "")
        if not forward_id:
            return []
        try:
            resp = await bot.get_forward_msg(id=forward_id)
        except Exception as exc:
            logger.debug(f"查名片: 获取合并转发 {forward_id} 失败: {exc}")
            return []
        if isinstance(resp, dict):
            nodes = resp.get("messages") or resp.get("message")
        else:
            nodes = resp
    if isinstance(nodes, dict):
        nodes = [nodes]
    return nodes if isinstance(nodes, list) else []


def _sender(node) -> tuple[int, str]:
    if not isinstance(node, dict):
        return 0, ""
    if node.get("type") == "node":
        data = node.get("data") or {}
        qq = data.get("user_id") or data.get("uin")
        name = data.get("nickname") or data.get("name") or ""
        return _int(qq), str(name).strip()
    sender = node.get("sender") or {}
    qq = sender.get("user_id") or node.get("user_id") or node.get("uin")
    name = sender.get("nickname") or node.get("nickname") or ""
    return _int(qq), str(name).strip()


def _content(node):
    if not isinstance(node, dict):
        return []
    if node.get("type") == "node":
        data = node.get("data") or {}
        return data.get("content") or data.get("message")
    return node.get("content") or node.get("message")


async def _name_map(bot: Bot, group_id: int) -> dict[str, int]:
    """{昵称 / 群名片: qq}；同名多人的不收录。"""
    try:
        members = await bot.get_group_member_list(group_id=group_id)
    except Exception as exc:
        logger.debug(f"查名片: 获取群成员失败: {exc}")
        return {}
    found: dict[str, int] = {}
    ambiguous: set[str] = set()
    for member in members or []:
        if not isinstance(member, dict):
            continue
        qq = _int(member.get("user_id"))
        if qq <= 0:
            continue
        for key in (member.get("nickname"), member.get("card")):
            key = str(key or "").strip()
            if not key:
                continue
            if key in found and found[key] != qq:
                ambiguous.add(key)
            else:
                found[key] = qq
    for key in ambiguous:
        found.pop(key, None)
    return found


async def _send(bot: Bot, group_id: int, nodes: list[dict]) -> tuple[bool, str]:
    if not nodes:
        return False, ""
    try:
        resp = await bot.send_group_forward_msg(group_id=group_id, messages=nodes)
    except Exception as exc:
        logger.warning(f"查名片: 发送合并转发失败: {exc}")
        return False, ""
    if not isinstance(resp, dict):
        return True, ""
    ref = str(resp.get("forward_id") or resp.get("res_id") or resp.get("message_id") or "")
    return True, ref


async def _send_private(bot: Bot, nodes: list[dict]) -> tuple[bool, str]:
    """把内层转发发到机器人自己的私聊，避免在群里多出一条。"""
    target = _int(bot.self_id)
    if not nodes or target <= 0:
        return False, ""
    try:
        resp = await bot.send_private_forward_msg(user_id=target, messages=nodes)
    except Exception as exc:
        logger.warning(f"查名片: 发送内层转发到私聊失败: {exc}")
        return False, ""
    if not isinstance(resp, dict):
        return True, ""
    ref = str(resp.get("message_id") or resp.get("forward_id") or resp.get("res_id") or "")
    return True, ref


async def _build(
    bot: Bot,
    group_id: int,
    data: dict,
    depth: int,
    path: frozenset[str],
    seen: set,
    names: dict[str, int],
    sender: int,
) -> list[dict]:
    """重建一条合并转发的节点列表；嵌套转发先处理并排在卡片前面，同一个人只收一次。"""
    forward_id = str(data.get("id") or "")
    if forward_id:
        path = path | {forward_id}
    folders: list[dict] = []
    cards: list[dict] = []
    parsed = [(_sender(node), node) for node in await _fetch(bot, data)]
    journal.log("进度", f"查名片 群 {group_id} 展开第 {depth + 1} 层：{len(parsed)} 个节点")
    names_by_qq: dict[int, set[str]] = {}
    for (qq, name), _ in parsed:
        if qq > 0 and name:
            names_by_qq.setdefault(qq, set()).add(name)
    # 同一个 QQ 对上多个昵称，说明是协议端补的占位号，不能当真
    bad = {qq for qq, values in names_by_qq.items() if len(values) > 1}
    fallback = 0 if sender == ANON_QQ or sender in bad else sender
    for (qq, name), node in parsed:
        if qq <= 0 or qq == sender or qq == ANON_QQ or qq in bad:
            qq = names.get(name, 0)
        raw = _content(node)
        if isinstance(raw, dict):
            raw = [raw]
        nested = [seg for seg in normalize(raw) if seg["type"] == "forward"]
        built = False
        if nested and depth < MAX_DEPTH:
            inners = []
            for seg in nested:
                inner_id = str(seg["data"].get("id") or "")
                if inner_id in path:
                    continue
                inners.append(
                    await _build(bot, group_id, seg["data"], depth + 1, path, seen, names, sender)
                )
            if inners:
                results = await run_bounded(inners, lambda inner: _send_private(bot, inner))
                for sent, ref in results:
                    if sent and ref:
                        folders.append(_folder(qq or fallback, name, ref))
                        built = True
        key = qq or f"name:{name}"
        if not built and (qq > 0 or name) and key not in seen:
            seen.add(key)
            cards.append(_card(qq, name, fallback))
    return folders + cards


async def _rebuild(
    bot: Bot,
    group_id: int,
    data: dict,
    depth: int,
    path: frozenset[str],
    names: dict[str, int],
    sender: int,
) -> tuple[bool, str]:
    """重建并发送一条合并转发，返回（是否发出, 新转发的引用 id）。"""
    return await _send(
        bot,
        group_id,
        await _build(bot, group_id, data, depth, path, set(), names, sender),
    )


def _group_nodes(nodes: list, meta: dict, limit: int) -> list[list]:
    """按节点分组，保证每组序列化后是一份有效 JSON。"""
    groups: list[list] = []
    current: list = []
    for node in nodes:
        probe = {**meta, "part": 1, "parts": 1, "nodes": [*current, node]}
        try:
            size = len(json.dumps(probe, ensure_ascii=False, indent=2, default=str).encode("utf-8"))
        except Exception:
            size = 0
        if current and size > limit:
            groups.append(current)
            current = [node]
        else:
            current.append(node)
    if current:
        groups.append(current)
    return groups


def _save_debug(message_id: int, nodes: list, meta: dict) -> Path:
    data = json.dumps({**meta, "nodes": nodes}, ensure_ascii=False, indent=2, default=str)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    if len(data.encode("utf-8")) <= DEBUG_LIMIT:
        path = DEBUG_DIR / f"forward_{message_id}.json"
        path.write_text(data, encoding="utf-8")
        return path
    groups = _group_nodes(nodes, meta, DEBUG_LIMIT)
    path = DEBUG_DIR / f"forward_{message_id}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for index, group in enumerate(groups, 1):
            part = {**meta, "part": index, "parts": len(groups), "nodes": group}
            zf.writestr(
                f"part_{index:02d}.json",
                json.dumps(part, ensure_ascii=False, indent=2, default=str),
            )
    return path


async def _debug(bot: Bot, event: MessageEvent) -> None:
    """把回复的合并转发原始数据私聊给主人：短的发 json，长的按节点分组打包成 zip。"""
    journal.trigger(event, "查名片调试")
    reply = getattr(event, "reply", None)
    if reply is None:
        await matcher.finish("请回复要查的消息")
    seg = next((item for item in reply.message if item.type == "forward"), None)
    if seg is None:
        await matcher.finish("请回复合并转发")
    nodes = await _fetch(bot, seg.data)
    total = len(nodes)
    if not total:
        await matcher.finish("没有取到节点")
    meta = {
        "message_id": reply.message_id,
        "forward_id": seg.data.get("id"),
        "total": total,
    }
    path = await asyncio.to_thread(_save_debug, reply.message_id, nodes, meta)
    try:
        await bot.send_private_msg(
            user_id=event.user_id, message=f"{reply.message_id}\n共有 {total} 项数据"
        )
    except Exception as exc:
        logger.warning(f"查名片调试发送失败: {exc}")
        await matcher.finish("私聊发送失败")
    try:
        await bot.call_api(
            "upload_private_file",
            user_id=event.user_id,
            file=str(path),
            name=path.name,
        )
    except Exception as exc:
        logger.warning(f"查名片调试文件发送失败: {exc}")
        await matcher.finish("文件发送失败")


async def _cards(bot: Bot, event: MessageEvent, group_id: int, private: bool) -> None:
    journal.trigger(event, "查名片", f"群 {group_id}")
    reply = getattr(event, "reply", None)
    if reply is None:
        await matcher.finish("请回复要查的消息")
    forwards = [seg for seg in reply.message if seg.type == "forward"]
    if not forwards:
        qq = _int(reply.sender.user_id)
        if qq <= 0:
            await matcher.finish("查不到发送者")
        if private:
            await bot.send_group_msg(group_id=group_id, message=MessageSegment.contact_user(qq))
            return
        await matcher.finish(MessageSegment.contact_user(qq))
    sender = _int(reply.sender.user_id)
    names = await _name_map(bot, group_id)
    for seg in forwards:
        sent, _ = await _rebuild(bot, group_id, seg.data, 0, frozenset(), names, sender)
        if sent:
            return
    await matcher.finish("没有查到可发送的名片")


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or not is_master(event.user_id):
        return
    text = event.get_plaintext().strip()
    if text == DEBUG:
        await _debug(bot, event)
        return
    if text == COMMAND:
        await _cards(bot, event, event.group_id, False)


@matcher.handle()
async def _(bot: Bot, event: PrivateMessageEvent):
    remote = parse_remote(event)
    if remote is None:
        return
    group_id, text = remote
    if text not in (COMMAND, DEBUG):
        return
    if group_id <= 0:
        await matcher.finish("群号无效")
    if text == DEBUG:
        await _debug(bot, event)
        return
    await _cards(bot, event, group_id, True)
