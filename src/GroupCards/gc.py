"""群卡片 / 群邀请卡片检测：命中后撤回，并按次数阶梯禁言、踢黑。

检查 json / xml 卡片与 contact 段，转发内的卡片也检查；群名片、群聊推荐、群邀请都算，
推荐好友不算。阶梯与链接 / 群文件一致：1 小时 -> 1 天 -> 踢黑。
违规次数持久化在 data/groupcard_counter.db。
"""

import json
import re
import sqlite3
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from src.Common.forward import iter_forward, normalize
from src.Common.guard import is_exempt
from src.Common.names import event_name, fetch_name
from src.Log import journal
from src.Log.devlog import duration, log
from src.Manage.ops import ops

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "groupcard_counter.db"

# 第 1 次禁言 1 小时，第 2 次禁言 1 天，第 3 次踢黑（踢出并拒绝再次加群）
STEPS = [60 * 60, 24 * 60 * 60, "ban"]

INVITE_WORDS = ("邀请你加入群聊", "邀请加群")
GROUP_TAGS = {"群聊", "群聊推荐", "群名片", "QQ群"}
GROUP_URL = re.compile(
    r"card_type=group|join_troop|mqqapi://group/|qun\.qq\.com|qm\.qq\.com", re.I
)
NUMBER = re.compile(r"(?:[?&](?:uin|troop_uin)=|/gh/)(\d+)")
MAX_FIELDS = 500

matcher = on_message()


def fields(value):
    """展开卡片里的（键, 值），限制数量，避免异常数据拖慢检测。"""
    stack, count = [value], 0
    while stack and count < MAX_FIELDS:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                yield str(key), child
                count += 1
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def unwrap(data):
    """json 段的 data 里可能再套字符串或 {"data": ...}，解成卡片对象。"""
    value = data
    for _ in range(3):
        if isinstance(value, dict) and "data" in value and not any(
            key in value for key in ("meta", "app", "prompt", "view")
        ):
            value = value["data"]
        elif isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                return None
        else:
            break
    return value if isinstance(value, dict) else None


def label(name: str, code: str) -> str:
    name = " ".join(name.split())
    if name and code:
        return f"{name}（{code}）"
    return name or code


def classify(card: dict) -> tuple[str, str] | None:
    invite = group = False
    names = {"groupname": "", "nickname": "", "title": ""}
    code = url_code = ""
    for key, value in fields(card):
        low = key.lower()
        if low == "groupinvite":
            invite = True
        if not isinstance(value, str):
            if low == "groupcode" and not code:
                code = str(value)
            continue
        text = value
        if low in ("prompt", "brief") and any(word in text for word in INVITE_WORDS):
            invite = True
        if low == "tag" and text.strip() in ("邀请加群", "邀请你加入群聊"):
            invite = True
        if (
            (low in ("prompt", "title") and text.startswith("群名片"))
            or (low == "tag" and text.strip() in GROUP_TAGS)
            or (low == "bizsrc" and text == "qun.share")
            or GROUP_URL.search(text)
            or (low == "avatar" and "/gh/" in text)
        ):
            group = True
        if low in names and not names[low]:
            names[low] = text
        if low == "groupcode" and not code:
            code = text
        if not url_code and (low == "avatar" or GROUP_URL.search(text)):
            found = NUMBER.search(text)
            if found:
                url_code = found[1]
    code = code or url_code
    name = names["groupname"] or names["nickname"] or names["title"]
    if invite:
        return "群邀请卡片", label(name, code)
    if group:
        return "群卡片", label(name, code)
    return None


def classify_xml(text: str) -> tuple[str, str] | None:
    if any(word in text for word in INVITE_WORDS):
        return "群邀请卡片", ""
    if GROUP_URL.search(text) or "群名片" in text:
        return "群卡片", ""
    return None


def inspect(segment: dict) -> tuple[str, str] | None:
    kind, data = segment["type"], segment["data"]
    if kind == "contact":
        if str(data.get("type") or "").lower() != "group":
            return None
        return "群卡片", str(data.get("id") or "").strip()
    if kind == "json":
        card = unwrap(data)
        return classify(card) if isinstance(card, dict) else None
    if kind == "xml":
        return classify_xml(str(data.get("data") or ""))
    return None


def find(message) -> tuple[str, str] | None:
    for segment in normalize(message):
        found = inspect(segment)
        if found:
            return found
    return None


def short(text: str, limit: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def bump(group_id: int, qq: int) -> int:
    table = f"group_{group_id}"
    with sqlite3.connect(DB) as db:
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} (qq INTEGER PRIMARY KEY, count INTEGER NOT NULL)")
        db.execute(f"INSERT INTO {table} VALUES (?, 1) ON CONFLICT(qq) DO UPDATE SET count = count + 1", (qq,))
        return db.execute(f"SELECT count FROM {table} WHERE qq = ?", (qq,)).fetchone()[0]


def reset(group_id: int, qq: int):
    with sqlite3.connect(DB) as db:
        db.execute(f"DELETE FROM group_{group_id} WHERE qq = ?", (qq,))


async def punish(
    bot: Bot, group_id: int, user_id: int, why: str, nickname: str = "", source=None
):
    if not ops.available(group_id, user_id):
        return
    n = bump(group_id, user_id)
    step = STEPS[min(n, len(STEPS)) - 1]
    if step == "ban":
        if await ops.ban(bot, group_id, user_id, announce=True):
            reset(group_id, user_id)
            log(
                "ban",
                f"{group_id} {user_id} 第{n}次 踢黑（{why}），计数器已清空",
                nickname=nickname,
                action="踢黑",
                reason=why,
                counter=0,
                source=source,
            )
    elif await ops.mute(bot, group_id, user_id, step):
        log(
            "mute",
            f"{group_id} {user_id} 第{n}次 禁言{step}秒（{why}）",
            nickname=nickname,
            action=f"禁言{duration(step)}",
            reason=why,
            counter=n,
            source=source,
        )


@matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or event.user_id == event.self_id:
        return
    if await is_exempt(bot, event):
        return
    found = find(event.message)
    if found is None:
        async for segments in iter_forward(bot, event.message):
            found = find(segments)
            if found:
                break
    if found is None:
        return
    kind, detail = found
    detail = short(detail)
    reason = f"{kind} “{detail}”" if detail else kind
    journal.trigger(event, kind, f"“{detail}”" if detail else "")
    name = event_name(event) or await fetch_name(bot, event.group_id, event.user_id)
    recalled = await ops.recall(bot, event.message_id)
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回 {event.message_id} {reason}"
        + ("" if recalled else "，撤回失败"),
    )
    await punish(bot, event.group_id, event.user_id, reason, name, source=event)
