"""档案：每条日志导出存成一条合并转发，按 QQ 汇总查询；主人可清空某个人的全部记录。"""

import asyncio
import base64
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent
from nonebot.log import logger

from src.Records import counters
from src.Log import journal
from src.Log.dev import make_nodes
from src.Common.forward import normalize, send_forward
from src.Common.guard import is_admin_or_owner, is_master
from src.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "archive.db"
AVATAR = "https://q.qlogo.cn/g?b=qq&nk={}&s=640"
QUERY = re.compile(r"查\s*(\d+)")
CLEAR = re.compile(r"清空\s*(\d+)")

matcher = on_message()


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB)
    db.execute(
        "CREATE TABLE IF NOT EXISTS records ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, qq INTEGER NOT NULL, "
        "group_id INTEGER NOT NULL, kind TEXT NOT NULL, at INTEGER NOT NULL, "
        "ref TEXT NOT NULL, message_id TEXT, dev_ref TEXT, dev_message_id TEXT)"
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(records)")}
    for name in ("dev_ref", "dev_message_id"):
        if name not in columns:
            db.execute(f"ALTER TABLE records ADD COLUMN {name} TEXT")
    db.commit()
    return db


def _target(text: str) -> tuple[int, int]:
    """日志正文开头的“群号 QQ”，解析不出返回 (0, 0)。"""
    parts = text.split(maxsplit=2)
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    return 0, 0


async def add(bot: Bot, text: str, parts, kind: str, at: int, dev: dict | None = None):
    """把一条日志导出存进机器人私聊，并记下开发群 / 私聊两份转发引用。"""
    group_id, qq = _target(text)
    if bot is None or qq <= 0:
        return
    try:
        resp = await bot.send_private_forward_msg(
            user_id=int(bot.self_id), messages=await make_nodes(parts, bot)
        )
    except Exception as exc:
        logger.warning(f"档案保存失败：群 {group_id} QQ {qq} {kind}：{exc}")
        return
    if not isinstance(resp, dict):
        resp = {}
    # 嵌套转发要用 forward_id（resId），message_id 只是短消息 id
    ref = str(resp.get("forward_id") or resp.get("res_id") or resp.get("message_id") or "")
    if not ref:
        logger.warning(f"档案保存失败：群 {group_id} QQ {qq} {kind} 没有转发 id")
        return
    dev = dev if isinstance(dev, dict) else {}
    dev_ref = str(
        dev.get("forward_id") or dev.get("res_id") or dev.get("message_id") or ""
    )
    try:
        with closing(_connect()) as db:
            db.execute(
                "INSERT INTO records "
                "(qq, group_id, kind, at, ref, message_id, dev_ref, dev_message_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    qq,
                    group_id,
                    kind,
                    at,
                    ref,
                    str(resp.get("message_id") or ""),
                    dev_ref,
                    str(dev.get("message_id") or ""),
                ),
            )
            db.commit()
    except Exception as exc:
        logger.warning(f"档案写入失败：群 {group_id} QQ {qq} {kind}：{exc}")


def refs(qq: int) -> list[str]:
    with closing(_connect()) as db:
        return [
            str(ref)
            for (ref,) in db.execute(
                "SELECT ref FROM records WHERE qq = ? ORDER BY at, id", (qq,)
            )
        ]


def _rows(qq: int) -> list[tuple[int, str, str, str, str]]:
    with closing(_connect()) as db:
        rows = []
        for row_id, ref, message_id, dev_ref, dev_message_id in db.execute(
            "SELECT id, ref, message_id, dev_ref, dev_message_id "
            "FROM records WHERE qq = ? ORDER BY at, id",
            (qq,),
        ):
            rows.append(
                (
                    int(row_id),
                    str(ref),
                    str(message_id or ""),
                    str(dev_ref or ""),
                    str(dev_message_id or ""),
                )
            )
        return rows


def _cq_forward_id(text: str) -> str:
    match = re.search(r"\[CQ:forward(?:,([^\]]*))?\]", text)
    for item in (match[1] if match else "").split(","):
        key, _, value = item.partition("=")
        if key == "id" and value:
            return value
    return ""


async def _forward_ref(bot: Bot, row: tuple[int, str, str, str, str]) -> str:
    """旧记录 ref 存成了短消息 id，用 get_msg 找回合并转发的 resId。"""
    row_id, ref, message_id = row[:3]
    if not ref or not message_id or ref != message_id:
        return ref
    try:
        msg = await bot.call_api("get_msg", message_id=message_id)
    except Exception:
        return ref
    if not isinstance(msg, dict):
        return ref
    resolved = _cq_forward_id(str(msg.get("raw_message") or ""))
    if not resolved:
        for segment in normalize(msg.get("message")):
            if segment["type"] == "forward":
                resolved = str(segment["data"].get("id") or "")
                break
    if not resolved or resolved == ref:
        return ref
    try:
        with closing(_connect()) as db:
            db.execute("UPDATE records SET ref = ? WHERE id = ?", (resolved, row_id))
            db.commit()
    except Exception:
        pass
    return resolved


async def _resolved(
    bot: Bot, row: tuple[int, str, str, str, str]
) -> tuple[str, str, str, str]:
    return (
        row[3],
        row[4],
        await _forward_ref(bot, row),
        row[2],
    )


async def _call(bot: Bot, api: str, **params) -> dict:
    """先带 no_cache 调一次，失败再试不带。"""
    for extra in ({"no_cache": True}, {}):
        try:
            resp = await bot.call_api(api, **params, **extra)
        except Exception:
            continue
        if isinstance(resp, dict):
            return resp
    return {}


async def _info(bot: Bot, qq: int, group_id: int) -> dict:
    info = await _call(bot, "get_stranger_info", user_id=qq)
    if group_id:
        member = await _call(
            bot, "get_group_member_info", group_id=group_id, user_id=qq
        )
        for key in ("uid", "qid", "nickname", "card"):
            if member.get(key) and not info.get(key):
                info[key] = member[key]
    return info


def _name(info: dict, qq: int) -> str:
    return str(info.get("card") or info.get("nickname") or "").strip() or str(qq)


def _id(info: dict, *keys) -> str:
    for key in keys:
        value = str(info.get(key) or "").strip()
        if value and value != "0":
            return value
    return "无"


async def _avatar(qq: int) -> dict:
    try:
        from src.Common import shot

        raw = await shot.avatar(qq)
    except Exception:
        raw = None
    if raw:
        return {
            "type": "image",
            "data": {"file": "base64://" + base64.b64encode(raw).decode()},
        }
    return {"type": "image", "data": {"file": AVATAR.format(qq)}}


def _node(qq: int, name: str, content: list[dict]) -> dict:
    return {
        "type": "node",
        "data": {"user_id": str(qq), "nickname": name, "content": content},
    }


async def _inner(bot: Bot, refs: list[str]) -> list[dict] | None:
    """优先取开发群里的这条合并转发，取不到再取私聊里的。"""
    for ref in refs:
        if not ref:
            continue
        try:
            resp = await bot.call_api("get_forward_msg", id=ref)
        except Exception:
            continue
        messages = resp.get("messages") if isinstance(resp, dict) else resp
        nodes = []
        for message in messages or []:
            if not isinstance(message, dict):
                continue
            sender = message.get("sender")
            sender = sender if isinstance(sender, dict) else {}
            content = message.get("content")
            if content is None:
                content = message.get("message")
            if isinstance(content, dict):
                content = [content]
            content = normalize(content)
            if not content:
                continue
            data = {
                "user_id": str(sender.get("user_id") or bot.self_id),
                "nickname": str(sender.get("nickname") or ""),
                "content": content,
            }
            if message.get("time") is not None:
                data["time"] = message.get("time")
            nodes.append({"type": "node", "data": data})
        if nodes:
            return nodes
    return None


async def _build(
    bot: Bot, qq: int, info: dict, total: int, items: list[tuple[str, str, str, str]]
) -> list[dict]:
    name = _name(info, qq)
    text = "\n".join(
        [
            f"用户: {name}",
            f"UID: {qq}",
            f"QID: {_id(info, 'qid')}",
            f"UUID: {_id(info, 'uid', 'uuid')}",
            f"总计数器: {total}",
        ]
    )
    nodes = [
        _node(
            qq,
            name,
            [await _avatar(qq), {"type": "text", "data": {"text": text}}],
        )
    ]
    inners = await run_bounded(
        items, lambda item: _inner(bot, [item[0], item[2]])
    )
    for (dev_ref, dev_message_id, ref, message_id), inner in zip(items, inners):
        if inner:
            nodes.append(_node(qq, name, inner))
        elif dev_message_id or message_id:
            nodes.append(
                {
                    "type": "node",
                    "data": {
                        "id": str(dev_message_id or message_id),
                        "user_id": str(qq),
                        "nickname": name,
                    },
                }
            )
        else:
            nodes.append(
                _node(
                    qq,
                    name,
                    [{"type": "forward", "data": {"id": dev_ref or ref}}],
                )
            )
    return nodes


async def _query(bot: Bot, event: MessageEvent, qq: int):
    journal.trigger(event, "查档案", f"QQ {qq}")
    group_id = getattr(event, "group_id", 0) or 0
    info = await _info(bot, qq, group_id)
    total = await asyncio.to_thread(counters.total, qq)
    rows = await asyncio.to_thread(_rows, qq)
    items = await run_bounded(rows, lambda row: _resolved(bot, row))
    if not items and not info and not total:
        await matcher.finish("查无此人或暂无档案")
    nodes = await _build(bot, qq, info, total, items)
    is_group = isinstance(event, GroupMessageEvent)
    await send_forward(
        bot,
        group_id if is_group else event.user_id,
        nodes,
        private=not is_group,
    )
    await matcher.finish()


async def _clear_records(bot: Bot, qq: int) -> tuple[int, int, int]:
    with closing(_connect()) as db:
        rows = db.execute(
            "SELECT message_id, ref, dev_message_id, dev_ref FROM records WHERE qq = ?",
            (qq,),
        ).fetchall()
        db.execute("DELETE FROM records WHERE qq = ?", (qq,))
        db.commit()

    targets: list[str] = []
    for message_id, ref, dev_message_id, dev_ref in rows:
        for target in (dev_message_id or dev_ref, message_id or ref):
            target = str(target or "")
            if target and target not in targets:
                targets.append(target)

    async def recall(target: str) -> bool:
        try:
            await bot.call_api("delete_msg", message_id=target)
            return True
        except Exception:
            return False

    removed = sum(await run_bounded(targets, recall))
    return len(rows), len(targets), len(targets) - removed


async def _clear(bot: Bot, event: MessageEvent, qq: int):
    journal.trigger(event, "清空档案", f"QQ {qq}")
    count, attempted, failed = await _clear_records(bot, qq)
    removed = await asyncio.to_thread(counters.clear_person, qq)
    from src.Manage import kick, permanent_mute

    unbanned = await asyncio.to_thread(kick.unban, qq)
    mutes = await asyncio.to_thread(permanent_mute.clear, qq)
    if not (count or removed or unbanned or mutes):
        await matcher.finish(f"QQ {qq} 没有可清空的数据")
    report = [
        f"已清空 QQ {qq}",
        f"档案: {count} 条（导出消息撤回 {attempted - failed} 条，未能撤回 {failed} 条）",
        f"计数器: {removed} 条",
        f"全群拉黑: {'已清除' if unbanned else '无记录'}",
        f"永久禁言: {len(mutes)} 个群" if mutes else "永久禁言: 无记录",
    ]
    await matcher.finish("\n".join(report))


@matcher.handle()
async def _(bot: Bot, event: MessageEvent):
    text = event.get_plaintext().strip()
    if (matched := CLEAR.fullmatch(text)) is not None:
        if is_master(event.user_id):
            await _clear(bot, event, int(matched[1]))
        return
    if (matched := QUERY.fullmatch(text)) is not None and (
        is_master(event.user_id) or await is_admin_or_owner(bot, event)
    ):
        await _query(bot, event, int(matched[1]))
