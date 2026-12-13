"""主人发送「查名片」并回复消息时，把发送者的名片发出去。

普通消息直接发一张联系人卡片；合并转发逐条换成发送者的卡片再重建转发，
嵌套转发同样递归重建；优先上传成转发资源后引用，协议端不支持上传时退回单独发送。
同一层里转发节点排在卡片前面，像文件管理器里的文件夹和文件。
"""

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from plugin.src.forward import normalize
from plugin.src.guard import is_master

COMMAND = "查名片"
MAX_DEPTH = 8  # 嵌套转发最多展开几层，再深就改发该节点发送者的名片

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


def _card(qq: int, name: str) -> dict:
    return _node(qq, name, [{"type": "contact", "data": {"type": "qq", "id": str(qq)}}])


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
        name = data.get("card") or data.get("nickname") or data.get("name") or ""
        return _int(qq), str(name).strip()
    sender = node.get("sender") or {}
    qq = sender.get("user_id") or node.get("user_id") or node.get("uin")
    name = (
        sender.get("card")
        or sender.get("nickname")
        or node.get("card")
        or node.get("nickname")
        or ""
    )
    return _int(qq), str(name).strip()


def _content(node):
    if not isinstance(node, dict):
        return []
    if node.get("type") == "node":
        data = node.get("data") or {}
        return data.get("content") or data.get("message")
    return node.get("content") or node.get("message")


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


async def _ref(bot: Bot, group_id: int, nodes: list[dict]) -> str:
    """优先上传成转发资源（不发消息）拿引用 id，协议端不支持时退回发送。"""
    if not nodes:
        return ""
    try:
        resp = await bot.upload_forward_msg(group_id=group_id, messages=nodes)
    except Exception:
        resp = None
    if isinstance(resp, dict):
        ref = str(resp.get("res_id") or resp.get("forward_id") or "")
        if ref:
            return ref
    sent, ref = await _send(bot, group_id, nodes)
    return ref if sent else ""


async def _build(
    bot: Bot, group_id: int, data: dict, depth: int, path: frozenset[str]
) -> list[dict]:
    """重建一条合并转发的节点列表；嵌套转发先处理并排在卡片前面。"""
    forward_id = str(data.get("id") or "")
    if forward_id:
        path = path | {forward_id}
    folders: list[dict] = []
    cards: list[dict] = []
    for node in await _fetch(bot, data):
        qq, name = _sender(node)
        raw = _content(node)
        if isinstance(raw, str):
            try:
                raw = Message(raw)
            except Exception:
                raw = [{"type": "text", "data": {"text": raw}}]
        elif isinstance(raw, dict):
            raw = [raw]
        nested = [seg for seg in normalize(raw) if seg["type"] == "forward"]
        built = False
        if nested and depth < MAX_DEPTH:
            for seg in nested:
                inner_id = str(seg["data"].get("id") or "")
                if inner_id in path:
                    continue
                inner = await _build(bot, group_id, seg["data"], depth + 1, path)
                ref = await _ref(bot, group_id, inner)
                if ref:
                    folders.append(_folder(qq or _int(bot.self_id), name, ref))
                    built = True
        if not built and qq > 0:
            cards.append(_card(qq, name))
    return folders + cards


async def _rebuild(
    bot: Bot, group_id: int, data: dict, depth: int, path: frozenset[str]
) -> tuple[bool, str]:
    """重建并发送一条合并转发，返回（是否发出, 新转发的引用 id）。"""
    return await _send(bot, group_id, await _build(bot, group_id, data, depth, path))


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or not is_master(event.user_id):
        return
    if event.get_plaintext().strip() != COMMAND:
        return
    reply = event.reply
    if reply is None:
        await matcher.finish("请回复要查的消息")
    forwards = [seg for seg in reply.message if seg.type == "forward"]
    if not forwards:
        qq = _int(reply.sender.user_id)
        if qq <= 0:
            await matcher.finish("查不到发送者")
        await matcher.finish(MessageSegment.contact_user(qq))
    for seg in forwards:
        sent, _ = await _rebuild(bot, event.group_id, seg.data, 0, frozenset())
        if sent:
            return
    await matcher.finish("没有查到可发送的名片")
