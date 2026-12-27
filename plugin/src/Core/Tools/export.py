"""主人发送「导出数据」时，把 data / log 打包成 zip 私发；群里另回一句已私发。"""

import asyncio
import zipfile
from datetime import datetime
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent
from nonebot.log import logger

from plugin.src.Core.Log import journal
from plugin.src.Core.Common.guard import MASTERS, is_master
from plugin.src.Core.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[4]
SOURCES = (ROOT / "data", ROOT / "log")
OUT = ROOT / "log" / "exports"  # 导出文件放这里，打包时跳过，免得把上一次导出卷进去
COMMAND = "导出数据"

matcher = on_message()


def pack() -> tuple[Path, int, int]:
    """把 data / log 按原目录结构写进 zip，返回（路径, 文件数, 总字节数）。"""
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"data_{datetime.now():%Y%m%d_%H%M%S}.zip"
    files = size = 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for base in SOURCES:
            for file in base.rglob("*"):
                if not file.is_file() or file.is_relative_to(OUT):
                    continue
                zf.write(file, file.relative_to(ROOT).as_posix())
                files += 1
                size += file.stat().st_size
                if files % 100 == 0:
                    journal.log("进度", f"数据导出已打包 {files} 个文件")
    return path, files, size


async def send(bot: Bot, path: Path, files: int, size: int) -> bool:
    """并发私发主人，返回是否至少发出去一份。"""
    text = f"[数据导出] {files} 个文件，共 {size / 1024:.1f} KB"

    async def one(master) -> bool:
        try:
            await bot.send_private_msg(user_id=int(master), message=text)
            await bot.call_api(
                "upload_private_file",
                user_id=int(master),
                file=str(path),
                name=path.name,
            )
            return True
        except Exception as exc:
            logger.warning(f"数据导出发送失败（{master}）：{exc}")
            return False

    return any(await run_bounded(MASTERS, one))


@matcher.handle()
async def _(bot: Bot, event: MessageEvent):
    if not is_master(event.user_id) or event.get_plaintext().strip() != COMMAND:
        return
    journal.trigger(event, "导出数据")
    journal.log("任务", "数据导出开始")
    path, files, size = await asyncio.to_thread(pack)
    journal.log("进度", f"数据导出打包完成：{files} 个文件，{size / 1024:.1f}KB")
    sent = await send(bot, path, files, size)
    journal.log("任务", f"数据导出{'完成' if sent else '失败'}：{path.name}")
    if isinstance(event, GroupMessageEvent):
        await matcher.finish(f"已私发 {path.name}" if sent else "导出失败，请查看日志")
