import asyncio
import traceback
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import nonebot
from nonebot.adapters import Event
from nonebot.adapters.onebot.v11 import Bot
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.message import run_postprocessor

from plugin.src.BannedWords import bw  # noqa: F401  导入即注册违禁词 matcher
from plugin.src.FileManage import fm  # noqa: F401  导入即注册群文件 matcher
from plugin.src.LinkQRs import lqs  # noqa: F401  导入即注册链接 / 二维码 matcher
from plugin.src import counters  # noqa: F401  导入即注册计数器查看 matcher
from plugin.src import export  # noqa: F401  导入即注册数据导出 matcher
from plugin.src.guard import MASTERS

try:
    from plugin.src import cards  # noqa: F401  导入即注册查名片 matcher
except Exception:
    logger.exception("加载查名片模块失败，已跳过")

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "log" / "error_reports"
WINDOW = 60  # 秒：每分钟最多发一条汇总，凑满这一分钟的报错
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
    path = _write_zip(batch)
    if not MASTERS:
        logger.warning(f"MASTERS 为空，错误报告只落盘：{path}")
        return
    bots = nonebot.get_bots()
    bot = bots.get(batch[0].bot_id) or next(iter(bots.values()), None)
    if bot is None:
        logger.warning(f"没有在线 Bot，错误报告未发送：{path}")
        return
    lines = [f"[错误报告] {batch[0].time:%m-%d %H:%M}（{len(batch)} 条）"]
    for i, err in enumerate(batch[:MAX_LINES], 1):
        lines.append(f"{i}. {err.where}: {err.summary}")
    if len(batch) > MAX_LINES:
        lines.append(f"…另有 {len(batch) - MAX_LINES} 条，见附件")
    text = "\n".join(lines)
    for master in MASTERS:
        try:
            await bot.send_private_msg(user_id=int(master), message=text)
        except Exception as e:
            logger.warning(f"错误报告发送失败（{master}）：{e}")
            continue
        try:
            await bot.call_api(
                "upload_private_file",
                user_id=int(master),
                file=str(path),
                name=path.name,
            )
        except Exception as e:
            logger.warning(f"错误报告附件发送失败（{master}）：{e}")


def _ensure_task() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_flush())


async def _flush() -> None:
    global _task
    await asyncio.sleep(WINDOW)
    batch, _pending[:] = _pending[:], []
    if batch:
        try:
            await _send(batch)
        except Exception:
            logger.exception("发送错误报告失败")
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
        _ensure_task()
    except Exception:
        logger.exception("记录错误报告失败")


if not MASTERS:
    logger.warning("MASTERS 为空，错误报告只落盘 log/error_reports/")
