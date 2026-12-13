"""主人发送「查看计数器」时，把本群每人的违禁词 / 群文件 / 链接 / 刷屏计数以聊天记录转发发送。

节点带昵称与 QQ 号，按总次数从大到小；100 人一条合并转发，超过 100 人时把各条转发再套进一条转发。
「清空计数器QQ号」清掉该人在本群各类计数器的记录，不加 QQ 号则清空本群全部。
"""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.guard import is_master

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"

DBS = (
    ("违禁词", DATA / "bannedwords_counter.db"),
    ("群文件", DATA / "file_counter.db"),
    ("链接", DATA / "linkqr_counter.db"),
    ("刷屏", DATA / "flood_counter.db"),
)
PAGE = 100
COMMAND = "查看计数器"
CLEAR = "清空计数器"

matcher = on_message()


def _has_table(db: sqlite3.Connection, table: str) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    )


def counts(group_id: int) -> dict[int, dict[str, int]]:
    """{qq: {"违禁词": 2, ...}}，只收本群有记录的人。"""
    table = f"group_{group_id}"
    found: dict[int, dict[str, int]] = {}
    for label, path in DBS:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as db:
            if not _has_table(db, table):
                continue
            for qq, n in db.execute(f"SELECT qq, count FROM {table}"):
                found.setdefault(int(qq), {})[label] = int(n)
    return found


def clear(group_id: int, qq: int | None = None) -> int:
    """删除本群三类计数器里该人的记录（qq 为 None 时删全部），返回删除的行数。"""
    table = f"group_{group_id}"
    removed = 0
    for _, path in DBS:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as db:
            if not _has_table(db, table):
                continue
            if qq is None:
                removed += db.execute(f"DELETE FROM {table}").rowcount
            else:
                removed += db.execute(f"DELETE FROM {table} WHERE qq = ?", (qq,)).rowcount
            db.commit()
    return removed


def node(qq: int, values: dict[str, int], name: str) -> dict:
    lines = [f"昵称：{name or '未知'}", f"QQ：{qq}"]
    lines += [f"{k} {v} 次" for k, v in values.items()]
    return {
        "type": "node",
        "data": {
            "user_id": str(qq),
            "nickname": name or str(qq),
            "content": [{"type": "text", "data": {"text": "\n".join(lines)}}],
        },
    }


async def member_names(bot: Bot, group_id: int) -> dict[int, str]:
    """{qq: 群名片 / 昵称}；接口失败时返回空表。"""
    try:
        members = await bot.get_group_member_list(group_id=group_id)
    except Exception:
        return {}
    found: dict[int, str] = {}
    for member in members or []:
        if not isinstance(member, dict):
            continue
        try:
            qq = int(member["user_id"])
        except (KeyError, TypeError, ValueError):
            continue
        found[qq] = str(member.get("card") or member.get("nickname") or "").strip()
    return found


async def stranger_name(bot: Bot, qq: int) -> str:
    """成员列表里没有的人，按 QQ 号查资料拿昵称。"""
    try:
        info = await bot.get_stranger_info(user_id=qq)
    except Exception:
        return ""
    if not isinstance(info, dict):
        return ""
    return str(info.get("nickname") or info.get("card") or "").strip()


async def display_names(bot: Bot, group_id: int, qqs) -> dict[int, str]:
    """成员列表优先；查不到的人再按 QQ 号搜索。"""
    found = await member_names(bot, group_id)
    for qq in qqs:
        if not found.get(qq):
            found[qq] = await stranger_name(bot, qq)
    return found


def wrapper(bot: Bot, page: int, message_id) -> dict:
    """外层转发里的一个节点：内容是指向该页合并转发的 forward。"""
    return {
        "type": "node",
        "data": {
            "user_id": str(bot.self_id),
            "nickname": f"第 {page} 页",
            "content": [{"type": "forward", "data": {"id": str(message_id)}}],
        },
    }


async def send(bot: Bot, group_id: int, nodes: list[dict]) -> None:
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
        group_id=group_id, messages=[wrapper(bot, i, m) for i, m in enumerate(ids, 1)]
    )


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or not is_master(event.user_id):
        return
    text = event.get_plaintext().strip()
    if (m := re.fullmatch(rf"{CLEAR}\s*(\d*)", text)) is not None:
        qq = int(m[1]) if m[1] else None
        if qq is None:
            if clear(event.group_id):
                await matcher.finish("已清空本群所有计数器")
            await matcher.finish("本群暂无计数器记录")
        if clear(event.group_id, qq):
            await matcher.finish(f"已清空 QQ {qq} 的计数器")
        await matcher.finish(f"QQ {qq} 在本群没有计数器记录")
    if text != COMMAND:
        return
    people = counts(event.group_id)
    if not people:
        await matcher.finish("本群暂无计数器记录")
    ranked = sorted(people.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))
    name_of = await display_names(bot, event.group_id, people)
    await send(
        bot,
        event.group_id,
        [node(qq, values, name_of.get(qq, "")) for qq, values in ranked],
    )
