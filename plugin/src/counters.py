"""主人发送「查看计数器」时，把本群每人的违禁词 / 群文件 / 链接计数以聊天记录转发发送。

每人一个节点；超过 50 人分页，每页一条合并转发。
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugin.src.guard import is_master

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"

DBS = (
    ("违禁词", DATA / "counter.db"),
    ("群文件", DATA / "file_counter.db"),
    ("链接", DATA / "linkqr_counter.db"),
)
PAGE = 50
COMMAND = "查看计数器"

matcher = on_message()


def counts(group_id: int) -> dict[int, list[str]]:
    """{qq: ["违禁词 2 次", ...]}，只收本群有记录的人。"""
    table = f"group_{group_id}"
    found: dict[int, list[str]] = {}
    for label, path in DBS:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue
            for qq, n in db.execute(f"SELECT qq, count FROM {table} ORDER BY qq"):
                found.setdefault(int(qq), []).append(f"{label} {int(n)} 次")
    return found


def node(qq: int, lines: list[str]) -> dict:
    return {
        "type": "node",
        "data": {
            "user_id": str(qq),
            "nickname": str(qq),
            "content": [{"type": "text", "data": {"text": "\n".join(lines)}}],
        },
    }


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or not is_master(event.user_id):
        return
    if event.get_plaintext().strip() != COMMAND:
        return
    people = counts(event.group_id)
    if not people:
        await matcher.finish("本群暂无计数器记录")
    nodes = [node(qq, lines) for qq, lines in sorted(people.items())]
    for i in range(0, len(nodes), PAGE):
        await bot.send_group_forward_msg(
            group_id=event.group_id, messages=nodes[i : i + PAGE]
        )
