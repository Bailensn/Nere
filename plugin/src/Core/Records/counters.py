"""主人发送「查看计数器」时，把本群每人的违禁词 / 群文件 / 链接 / 刷屏计数以聊天记录转发发送；
私聊发送「在群<群号>查看计数器」则查看目标群，结果私聊发回。

节点带昵称与 QQ 号，按总次数从大到小；100 人一条合并转发，超过 100 人时把各条转发再套进一条转发。
「清空计数器QQ号」清掉该人在本群各类计数器的记录，不加 QQ 号则清空本群全部；私聊可用「在群<群号>清空计数器[QQ]」。
"""

import asyncio
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    MessageEvent,
    PrivateMessageEvent,
)

from plugin.src.Core.Log import journal
from plugin.src.Core.Common.forward import send_forward
from plugin.src.Core.Common.guard import is_master
from plugin.src.Core.Common.remote import parse_remote
from plugin.src.Core.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[4]
DATA = ROOT / "data"

DBS = (
    ("违禁词", DATA / "bannedwords_counter.db"),
    ("群文件", DATA / "file_counter.db"),
    ("链接", DATA / "linkqr_counter.db"),
    ("刷屏", DATA / "flood_counter.db"),
)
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


def _tables(db: sqlite3.Connection) -> list[str]:
    return [
        str(name)
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'group_%'"
        )
    ]


def total(qq: int) -> int:
    """所有群、所有功能的计数器总和。"""
    found = 0
    for _, path in DBS:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as db:
            for table in _tables(db):
                row = db.execute(f"SELECT count FROM {table} WHERE qq = ?", (qq,)).fetchone()
                if row:
                    found += int(row[0])
    return found


def clear_person(qq: int) -> int:
    """删除这个 QQ 在所有群、所有功能里的计数器，返回删除的行数。"""
    removed = 0
    for _, path in DBS:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as db:
            for table in _tables(db):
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
    """成员列表优先；查不到的人再按 QQ 号并发搜索。"""
    found = await member_names(bot, group_id)
    missing = [qq for qq in qqs if not found.get(qq)]
    if missing:
        names = await run_bounded(missing, lambda qq: stranger_name(bot, qq))
        for qq, name in zip(missing, names):
            found[qq] = name
    return found


@matcher.handle()
async def _(bot: Bot, event: MessageEvent):
    if not is_master(event.user_id):
        return
    if isinstance(event, GroupMessageEvent):
        group_id, text = event.group_id, event.get_plaintext().strip()
    elif isinstance(event, PrivateMessageEvent):
        remote = parse_remote(event)
        if remote is None:
            return
        group_id, text = remote
    else:
        return
    private = isinstance(event, PrivateMessageEvent)
    label = f"群 {group_id} " if private else "本群"
    if (m := re.fullmatch(rf"{CLEAR}\s*(\d*)", text)) is not None:
        qq = int(m[1]) if m[1] else None
        if group_id <= 0:
            await matcher.finish("群号无效")
        journal.trigger(
            event,
            "清空计数器",
            f"群 {group_id}" + (f" QQ {qq}" if qq else " 全部"),
        )
        if qq is None:
            if await asyncio.to_thread(clear, group_id):
                await matcher.finish(f"已清空{label}所有计数器")
            await matcher.finish(f"{label}暂无计数器记录")
        if await asyncio.to_thread(clear, group_id, qq):
            await matcher.finish(f"已清空 QQ {qq} 的计数器")
        await matcher.finish(f"QQ {qq} 在{label}没有计数器记录")
    if text != COMMAND:
        return
    if group_id <= 0:
        await matcher.finish("群号无效")
    journal.trigger(event, "查看计数器", f"群 {group_id}")
    people = await asyncio.to_thread(counts, group_id)
    if not people:
        await matcher.finish(f"{label}暂无计数器记录")
    ranked = sorted(people.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))
    name_of = await display_names(bot, group_id, people)
    await send_forward(
        bot,
        event.user_id if private else group_id,
        [node(qq, values, name_of.get(qq, "")) for qq, values in ranked],
        private=private,
    )
