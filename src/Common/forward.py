"""展开与分页发送合并转发，供各功能复用。"""

from typing import Any, AsyncIterator

from src.Log import journal
from src.Common.workers import run_bounded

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


def _wrapper(bot, page: int, forward_id) -> dict:
    """外层转发里的一个节点：内容是指向该页合并转发的 forward。"""
    return {
        "type": "node",
        "data": {
            "user_id": str(bot.self_id),
            "nickname": f"第 {page} 页",
            "content": [{"type": "forward", "data": {"id": str(forward_id)}}],
        },
    }


async def send_forward(
    bot, target: int, nodes: list[dict], *, private: bool = False
) -> None:
    """发送合并转发；默认发到群，private=True 时发到私聊。超过 PAGE 个节点时拆页，再把各页套进外层转发。"""
    if not nodes:
        return

    async def send(messages):
        if private:
            return await bot.send_private_forward_msg(user_id=target, messages=messages)
        return await bot.send_group_forward_msg(group_id=target, messages=messages)

    pages = [nodes[i : i + PAGE] for i in range(0, len(nodes), PAGE)]
    if len(pages) == 1:
        await send(pages[0])
        return
    journal.log(
        "进度",
        f"合并转发分页发送：{len(nodes)} 个节点，{len(pages)} 页，"
        f"{'私聊' if private else '群'} {target}",
    )
    responses = await run_bounded(pages, send)
    ids = []
    for resp in responses:
        if not isinstance(resp, dict):
            return
        # forward 段要用 forward_id / resId；message_id 是短消息 id
        fid = resp.get("forward_id") or resp.get("res_id") or resp.get("message_id")
        if fid is None:  # 拿不到全部 id 就套不了外层，分页已各自发出
            return
        ids.append(fid)
    await send([_wrapper(bot, i, m) for i, m in enumerate(ids, 1)])
