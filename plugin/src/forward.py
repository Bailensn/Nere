"""展开与分页发送合并转发，供各功能复用。"""

from typing import Any, AsyncIterator

MAX_DEPTH = 3
MAX_NODES = 200
PAGE = 100  # 合并转发每页最多节点数


def normalize(message) -> list[dict]:
    """把 Message / 消息数组 / 字符串统一成 [{"type": ..., "data": {...}}]。"""
    if isinstance(message, str):
        return [{"type": "text", "data": {"text": message}}]
    segments: list[dict] = []
    for seg in message or []:
        if isinstance(seg, dict):
            if "type" in seg:
                segments.append({"type": str(seg["type"]), "data": seg.get("data") or {}})
        elif hasattr(seg, "type"):
            segments.append({"type": str(seg.type), "data": seg.data or {}})
    return segments


def _node_content(node: Any) -> Any:
    if not isinstance(node, dict):
        return None
    if node.get("type") == "node":
        return (node.get("data") or {}).get("content")
    return node.get("content") if "content" in node else node.get("message")


async def _fetch(bot, forward_id: str) -> list:
    try:
        resp = await bot.call_api("get_forward_msg", id=forward_id)
    except Exception:
        return []
    if isinstance(resp, dict):
        return resp.get("messages") or resp.get("message") or []
    return list(resp or [])


async def iter_forward(
    bot,
    message,
    depth: int = 0,
    seen: set[str] | None = None,
    count: list[int] | None = None,
) -> AsyncIterator[list[dict]]:
    """逐条给出转发内容里的 segment 列表，forward / node 递归展开。"""
    seen = set() if seen is None else seen
    count = [0] if count is None else count
    for seg in normalize(message):
        kind, data = seg["type"], seg["data"]
        if kind == "forward":
            nodes = data.get("content")
            if nodes is None:
                fid = str(data.get("id") or "")
                if not fid or fid in seen or depth >= MAX_DEPTH:
                    continue
                seen.add(fid)
                nodes = await _fetch(bot, fid)
        elif kind == "node":
            nodes = [data]
        else:
            continue
        for node in nodes or []:
            segments = normalize(_node_content(node))
            if not segments:
                continue
            count[0] += 1
            if count[0] > MAX_NODES:
                return
            yield segments
            async for nested in iter_forward(bot, segments, depth + 1, seen, count):
                yield nested


def _wrapper(bot, page: int, message_id) -> dict:
    """外层转发里的一个节点：内容是指向该页合并转发的 forward。"""
    return {
        "type": "node",
        "data": {
            "user_id": str(bot.self_id),
            "nickname": f"第 {page} 页",
            "content": [{"type": "forward", "data": {"id": str(message_id)}}],
        },
    }


async def send_forward(bot, group_id: int, nodes: list[dict]) -> None:
    """发送合并转发；超过 PAGE 个节点时拆页，再把各页套进外层转发。"""
    if not nodes:
        return
    pages = [nodes[i : i + PAGE] for i in range(0, len(nodes), PAGE)]
    if len(pages) == 1:
        await bot.send_group_forward_msg(group_id=group_id, messages=pages[0])
        return
    ids = []
    for page in pages:
        resp = await bot.send_group_forward_msg(group_id=group_id, messages=page)
        mid = resp.get("message_id") if isinstance(resp, dict) else None
        if mid is None:  # 拿不到 id 就套不了外层，剩下的分页按普通转发补发
            for rest in pages[len(ids) + 1 :]:
                await bot.send_group_forward_msg(group_id=group_id, messages=rest)
            return
        ids.append(mid)
    await bot.send_group_forward_msg(
        group_id=group_id, messages=[_wrapper(bot, i, m) for i, m in enumerate(ids, 1)]
    )
