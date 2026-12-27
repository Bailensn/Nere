import asyncio
import traceback
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import nonebot
from nonebot.adapters import Event
from nonebot.adapters.onebot.v11 import Adapter, Bot
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.message import run_postprocessor

nonebot.init()

driver = nonebot.get_driver()
driver.register_adapter(Adapter)

# 功能模块要在 nonebot.init() 之后导入，加载时会注册响应器
from src.AutoSend import autosend
from src.BannedWords import bw
from src.FileManage import fm
from src.Flood import flood
from src.GroupCards import gc
from src.LinkQRs import lqs
from src.Common.guard import MASTERS
from src.Common.workers import run_bounded
from src.Log import journal
from src.Log.dev import dev_group_id, notify_dev_report
from src.Manage import kick, mute_admin, permanent_mute, recall
from src.Records import archive, counters
from src.Tools import export

try:
    from src.Tools import cards
except Exception:
    logger.exception("加载查名片模块失败，已跳过")

ROOT = Path(__file__).resolve().parent
REPORT_DIR = ROOT / "log" / "error_reports"
WINDOW = 60  # 秒：每分钟最多发一条汇总
MAX_LINES = 20  # 消息正文最多列几条，其余只进 zip
SUMMARY_LIMIT = 80  # 每条报错摘要的最大字符数


@dataclass
class _Error:
    time: datetime
    bot_id: str
    where: str
    summary: str
    detail: str


_pending: list[_Error] = []
_task: asyncio.Task | None = None


def _summary(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    text = lines[0].strip() if lines and lines[0].strip() else ""
    text = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return text if len(text) <= SUMMARY_LIMIT else text[: SUMMARY_LIMIT - 1] + "…"


def _detail(bot: Bot, event: Event, where: str, exc: Exception) -> str:
    try:
        name = event.get_event_name()
    except Exception:
        name = type(event).__name__
    try:
        session = event.get_session_id()
    except Exception:
        session = "-"
    return (
        f"时间: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
        f"Bot: {bot.self_id}\n"
        f"事件: {name} {session}\n"
        f"响应器: {where}\n\n"
        + "".join(traceback.format_exception(exc))
    )


def _write_zip(batch: list[_Error]) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = REPORT_DIR / f"errors_{stamp}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, err in enumerate(batch, 1):
            zf.writestr(f"{i:02d}_{err.where}_{err.time:%H%M%S}.txt", err.detail + "\n")
    return path


async def _send(batch: list[_Error]) -> None:
    path = await asyncio.to_thread(_write_zip, batch)
    bots = nonebot.get_bots()
    bot = bots.get(batch[0].bot_id) or next(iter(bots.values()), None)
    lines = [f"【错误报告】{batch[0].time:%Y-%m-%d %H:%M}（{len(batch)} 条）", ""]
    for i, err in enumerate(batch[:MAX_LINES], 1):
        lines += [f"{i}. {err.where}", f"   {err.summary}", ""]
    if len(batch) > MAX_LINES:
        lines += [f"…另有 {len(batch) - MAX_LINES} 条，见附件", ""]
    text = "\n".join(lines).rstrip()
    target = dev_group_id()
    if target:
        if bot is not None and await notify_dev_report(text, path, bot=bot):
            return
        logger.warning(f"开发群 {target} 发送失败" + ("，改发主人私聊" if MASTERS else "，错误报告只落盘"))
    if not MASTERS:
        logger.warning(f"MASTERS 为空，错误报告只落盘：{path}")
        return
    if bot is None:
        logger.warning(f"没有在线 Bot，错误报告未发送：{path}")
        return

    async def one(master):
        try:
            await bot.send_private_msg(user_id=int(master), message=text)
        except Exception as e:
            logger.warning(f"错误报告发送失败（{master}）：{e}")
            return
        try:
            await bot.call_api(
                "upload_private_file",
                user_id=int(master),
                file=str(path),
                name=path.name,
            )
        except Exception as e:
            logger.warning(f"错误报告附件发送失败（{master}）：{e}")

    await run_bounded(MASTERS, one)


def _ensure_task() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_flush())


async def _flush() -> None:
    global _task
    await asyncio.sleep(WINDOW)
    batch, _pending[:] = _pending[:], []
    if batch:
        journal.log("任务", f"错误报告发送开始：{len(batch)} 条")
        try:
            await _send(batch)
        except Exception as exc:
            logger.exception("发送错误报告失败")
            journal.log("错误", f"错误报告发送失败：{_summary(exc)}")
        else:
            journal.log("任务", "错误报告发送完成")
    _task = asyncio.create_task(_flush()) if _pending else None


@run_postprocessor
async def report_error(
    bot: Bot,
    event: Event,
    matcher: Matcher,
    exception: Exception | None = None,
):
    if exception is None:
        return
    try:
        module = getattr(type(matcher), "module_name", None) or "unknown"
        where = module.rsplit(".", 1)[-1]
        _pending.append(
            _Error(
                time=datetime.now(),
                bot_id=str(bot.self_id),
                where=where,
                summary=_summary(exception),
                detail=_detail(bot, event, where, exception),
            )
        )
        journal.log("错误", f"{where} | {_summary(exception)}")
        _ensure_task()
    except Exception:
        logger.exception("记录错误报告失败")


if not MASTERS and not dev_group_id():
    logger.warning("MASTERS 为空且未配置开发群，错误报告只落盘 log/error_reports/")


if __name__ == "__main__":
    nonebot.run()
