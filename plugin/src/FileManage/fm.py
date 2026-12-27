"""群文件检测：命中 Forbidden.json 的群文件会被删除（撤回），并按次数阶梯禁言/踢黑。

每 10 分钟还会扫描全部群的群文件，删除违规文件（只删除，不处罚）；主人在群内发送「群文件巡查」可立即扫描本群，
私聊发送「在群<群号>群文件巡查」可扫描指定群。
除巡查回执外不发送任何消息，只写 log/ 下的日志；违规次数持久化在 data/file_counter.db。
"""

import asyncio
import re
import sqlite3
import time
from contextlib import suppress
from pathlib import Path

import nonebot
from nonebot import get_driver, on_message, on_notice
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    GroupUploadNoticeEvent,
    MessageEvent,
    PrivateMessageEvent,
)
from nonebot.log import logger

from plugin.src.Core.Log import journal
from plugin.src.Core.Log.devlog import duration, log
from plugin.src.Core.Common.forward import iter_forward
from plugin.src.Core.Common.guard import is_exempt, is_master
from plugin.src.Core.Common.names import event_name, fetch_name
from plugin.src.Core.Manage.ops import ops
from plugin.src.Core.Common.remote import parse_remote
from plugin.src.Core.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "file_counter.db"

# 第 1 次禁言 1 小时，第 2 次禁言 1 天，第 3 次踢黑（踢出并拒绝再次加群）
STEPS = [60 * 60, 24 * 60 * 60, "ban"]
SCAN_INTERVAL = 10 * 60  # 秒：定期扫描群文件的间隔
PATROL = "群文件巡查"  # 主人手动立即巡查群文件

SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}

try:
    import simdjson as _json
except ImportError:  # 部署环境没装 pysimdjson 时退回标准库，规则照常生效
    import json as _json


def parse_size(value) -> int:
    """支持 1073741824、"1G"、">=1G" 三种写法。"""
    if isinstance(value, (int, float)):
        return int(value)
    matched = re.fullmatch(r"(?:>=\s*)?(\d+(?:\.\d+)?)\s*([KMGT]?)B?", str(value).strip(), re.I)
    return int(float(matched.group(1)) * SIZE_UNITS[matched.group(2).upper()]) if matched else 0


# Forbidden.json 格式：{"extensions": [".apk", ...], "no_extension": true, "lazy": true, "min_size": "1G"}
CONFIG = _json.loads(Path(__file__).with_name("Forbidden.json").read_text("utf-8"))
EXTS: set[str] = {"." + str(ext).strip().lstrip(".").lower() for ext in CONFIG.get("extensions", [])}
NO_EXT = bool(CONFIG.get("no_extension", False))
LAZY = bool(CONFIG.get("lazy", True))  # 懒惰识别：文件名里带 .apk 就算，不要求在结尾
MIN_SIZE = parse_size(CONFIG.get("min_size", 0))

notice_matcher = on_notice()
message_matcher = on_message()
patrol_matcher = on_message()


def to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def human_size(size: int) -> str:
    for unit in ("T", "G", "M", "K"):
        base = SIZE_UNITS[unit]
        if size >= base:
            return f"{size / base:.1f}{unit}"
    return f"{size}B"


def strip_numeric_tail(name: str) -> str:
    """去掉末尾的纯数字后缀：app.apk.1 -> app.apk，x.zip.001 -> x.zip。"""
    while True:
        stem, dot, tail = name.rpartition(".")
        if not dot or not tail.isdigit() or not stem:
            return name
        name = stem


def detect(name: str, size: int) -> str | None:
    """命中规则时返回原因，未命中返回 None。"""
    lower = name.lower()
    base = strip_numeric_tail(lower)
    for ext in sorted(EXTS, key=len, reverse=True):
        hit = ext in lower if LAZY else (lower.endswith(ext) or base.endswith(ext))
        if hit:
            return f"后缀 {ext}"
    if NO_EXT and not Path(name).suffix:
        return "无后缀"
    if MIN_SIZE and size >= MIN_SIZE:
        return f"大小 {human_size(size)}"
    return None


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


@notice_matcher.handle()
async def _(bot: Bot, event: GroupUploadNoticeEvent):
    if not isinstance(event, GroupUploadNoticeEvent) or event.user_id == event.self_id:
        return
    if is_master(event.user_id):
        return
    file = event.file
    reason = detect(file.name, file.size)
    if not reason or await is_exempt(bot, event):
        return
    journal.trigger(event, "违规群文件", f"“{file.name}”（{reason}）")
    name = event_name(event) or await fetch_name(bot, event.group_id, event.user_id)
    deleted = await ops.recall_file(bot, event.group_id, file.id, file.busid)
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回群文件 “{file.name}”（{reason}）"
        + ("，已删除" if deleted else "，删除接口失败"),
    )
    await punish(
        bot,
        event.group_id,
        event.user_id,
        f"上传群文件 “{file.name}”（{reason}）",
        name,
        source=event,
    )


def file_info(data: dict):
    name = str(data.get("file_name") or data.get("file") or data.get("name") or "")
    if not name:
        return None
    return (
        name,
        to_int(data.get("file_size") or data.get("size")),
        data.get("file_id") or data.get("id"),
        data.get("busid"),
    )


async def handle_file(bot: Bot, event: GroupMessageEvent, info, source: str) -> bool:
    name, size, file_id, busid = info
    reason = detect(name, size)
    if not reason:
        return False
    journal.trigger(event, "违规群文件", f"{source} “{name}”（{reason}）")
    nickname = event_name(event) or await fetch_name(bot, event.group_id, event.user_id)
    await ops.recall(bot, event.message_id)
    deleted = bool(file_id) and await ops.recall_file(
        bot, event.group_id, str(file_id), to_int(busid)
    )
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回{source} {event.message_id} “{name}”（{reason}）"
        + ("，已删除" if deleted else ""),
    )
    await punish(
        bot, event.group_id, event.user_id, f"{source} “{name}”（{reason}）", nickname, source=event
    )
    return True


@message_matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    if not isinstance(event, GroupMessageEvent) or event.user_id == event.self_id:
        return
    if await is_exempt(bot, event):
        return
    for seg in event.message:
        if seg.type == "file":
            info = file_info(seg.data)
            if info and await handle_file(bot, event, info, "文件消息"):
                return
    async for segments in iter_forward(bot, event.message):
        for seg in segments:
            if seg["type"] == "file":
                info = file_info(seg["data"])
                if info and await handle_file(bot, event, info, "转发中的文件"):
                    return


async def group_files(bot: Bot, group_id: int):
    """并发遍历群根目录及子目录，逐条产出文件。"""
    pending = [None]
    seen: set[str] = set()

    async def fetch(folder_id):
        api = "get_group_files_by_folder" if folder_id else "get_group_root_files"
        params = {"group_id": group_id}
        if folder_id:
            params["folder_id"] = folder_id
        try:
            return await bot.call_api(api, **params)
        except Exception:
            logger.exception(f"获取群 {group_id} 文件列表失败（folder={folder_id}）")
            return None

    while pending:
        results = await run_bounded(pending, fetch)
        pending = []
        for data in results:
            if not isinstance(data, dict):
                continue
            for file in data.get("files") or []:
                if isinstance(file, dict):
                    yield file
            for folder in data.get("folders") or []:
                folder_id = folder.get("folder_id") if isinstance(folder, dict) else None
                folder_id = str(folder_id) if folder_id else ""
                if folder_id and folder_id not in seen:
                    seen.add(folder_id)
                    pending.append(folder_id)


async def is_scan_exempt(bot: Bot, group_id: int, user_id: int) -> bool:
    """定期扫描沿用上传事件的豁免：机器人、主人、群主和管理员。"""
    if user_id == to_int(bot.self_id) or is_master(user_id):
        return True
    if not user_id:
        return False
    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=True)
    except Exception:
        return False
    return info.get("role") in ("owner", "admin")


async def scan_group(bot: Bot, group_id: int) -> int:
    files = [file async for file in group_files(bot, group_id)]
    uploaders = sorted(
        {
            to_int(file.get("uploader") or file.get("uploader_id") or file.get("user_id"))
            for file in files
        }
    )
    exempt = dict(
        zip(
            uploaders,
            await run_bounded(
                uploaders, lambda uploader: is_scan_exempt(bot, group_id, uploader)
            ),
        )
    )

    async def one(file) -> int:
        info = file_info(file)
        if not info:
            return 0
        name, size, file_id, busid = info
        if not file_id:
            return 0
        uploader = to_int(file.get("uploader") or file.get("uploader_id") or file.get("user_id"))
        if exempt.get(uploader):
            return 0
        reason = detect(name, size)
        if not reason:
            return 0
        deleted = await ops.recall_file(bot, group_id, str(file_id), to_int(busid))
        log(
            "recall",
            f"{group_id} {uploader} 定期扫描撤回群文件 “{name}”（{reason}）"
            + ("，已删除" if deleted else "，删除接口失败"),
        )
        return int(deleted)

    return sum(await run_bounded(files, one))


async def scan_groups() -> int:
    bots = list(nonebot.get_bots().values())
    seen: set[int] = set()
    jobs = []

    async def list_groups(bot):
        try:
            groups = await bot.call_api("get_group_list")
        except Exception:
            logger.exception("获取群列表失败")
            return []
        return groups if isinstance(groups, list) else []

    for bot, groups in zip(bots, await run_bounded(bots, list_groups)):
        for group in groups:
            group_id = to_int(group.get("group_id")) if isinstance(group, dict) else 0
            if not group_id or group_id in seen:
                continue
            seen.add(group_id)
            jobs.append((bot, group_id))

    if not jobs:
        journal.log("任务", "群文件扫描：没有可扫描的群")
        return 0
    journal.log("任务", f"群文件扫描开始：{len(jobs)} 个群")
    done = 0

    async def one(job) -> int:
        nonlocal done
        bot, group_id = job
        try:
            count = await scan_group(bot, group_id)
        except Exception:
            logger.exception(f"扫描群 {group_id} 文件失败")
            count = 0
        done += 1
        journal.log(
            "进度", f"群文件扫描 {done}/{len(jobs)}：群 {group_id} 删除 {count} 个"
        )
        return count

    return sum(await run_bounded(jobs, one))


@patrol_matcher.handle()
async def _(bot: Bot, event: MessageEvent):
    if not is_master(event.user_id):
        return
    if isinstance(event, GroupMessageEvent):
        if event.get_plaintext().strip() != PATROL:
            return
        group_id = event.group_id
    elif isinstance(event, PrivateMessageEvent):
        remote = parse_remote(event)
        if remote is None or remote[1] != PATROL:
            return
        group_id = remote[0]
        if group_id <= 0:
            await patrol_matcher.finish("群号无效")
    else:
        return
    journal.trigger(event, "群文件巡查", f"群 {group_id}")
    n = await scan_group(bot, group_id)
    journal.log("进度", f"群文件巡查 群 {group_id}：删除 {n} 个")
    await patrol_matcher.finish(f"巡查完成，共删除{n}个文件")


async def _scan_loop():
    while True:
        await asyncio.sleep(SCAN_INTERVAL)
        journal.log("任务", "定期群文件扫描开始")
        started = time.monotonic()
        try:
            deleted = await scan_groups()
        except Exception:
            logger.exception("定期扫描群文件失败")
            journal.log("错误", "定期群文件扫描失败")
        else:
            journal.log(
                "任务",
                f"定期群文件扫描完成：删除 {deleted} 个文件，"
                f"耗时 {time.monotonic() - started:.1f}s",
            )


_task: asyncio.Task | None = None
driver = get_driver()


@driver.on_startup
async def _start_scan():
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_scan_loop())
        journal.log("任务", f"群文件定期扫描已启动，间隔 {SCAN_INTERVAL} 秒")


@driver.on_shutdown
async def _stop_scan():
    global _task
    task, _task = _task, None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
