"""统一日志：写 log/<kind>.log，并同步到开发群；撤回日志每 5 秒合并发送一次。"""

import asyncio
from datetime import datetime
from pathlib import Path

from plugin.src.Core.dev import dev_group_id, notify_dev

LOG = Path(__file__).resolve().parents[3] / "log"
LOG.mkdir(exist_ok=True)

KINDS = {"recall": "撤回", "kick": "踢出", "ban": "黑名单", "mute": "禁言"}
RECALL_WINDOW = 5.0  # 秒：撤回日志合并发送窗口
_recall_pending: list[tuple[datetime, str, str, str, str, int | None]] = []
_recall_task: asyncio.Task | None = None


def duration(seconds: int) -> str:
    for unit, size in (("天", 86400), ("小时", 3600), ("分钟", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}秒"


def _block(
    when: datetime,
    kind: str,
    text: str,
    nickname: str = "",
    action: str = "",
    reason: str = "",
    counter: int | None = None,
) -> str:
    group, _, rest = text.partition(" ")
    qq, _, body = rest.partition(" ")
    if not (group.isdigit() and qq.isdigit() and body):
        group = qq = ""
        body = text
    lines = [
        f"昵称: {nickname.strip() or '未知'}",
        f"QQ: {qq or '未知'}",
        f"群: {group or '未知'}",
        f"操作: {action or KINDS.get(kind, kind)}",
        f"时间: {when:%Y-%m-%d %H:%M}",
    ]
    if counter is not None:
        lines.append(f"当前计数器: {'无' if counter == 0 else counter}")
    lines.append(f"原因: {' '.join((reason or body or '无').splitlines())}")
    return "\n".join(lines)


def log(
    kind: str,
    text: str,
    *,
    nickname: str = "",
    action: str = "",
    reason: str = "",
    counter: int | None = None,
):
    global _recall_task
    now = datetime.now()
    with (LOG / f"{kind}.log").open("a", encoding="utf-8") as f:
        f.write(f"{now:%Y-%m-%d %H:%M:%S} {text}\n")
    if not dev_group_id():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if kind == "recall":
        _recall_pending.append((now, text, nickname, action, reason, counter))
        if _recall_task is None or _recall_task.done() or _recall_task.get_loop() is not loop:
            _recall_task = loop.create_task(_flush_recall())
    else:
        line = _block(now, kind, text, nickname, action, reason, counter)
        loop.create_task(notify_dev(line))


async def _flush_recall():
    global _recall_task
    await asyncio.sleep(RECALL_WINDOW)
    entries, _recall_pending[:] = _recall_pending[:], []
    try:
        if entries:
            blocks = [
                _block(when, "recall", text, nickname, action, reason, counter)
                for when, text, nickname, action, reason, counter in entries
            ]
            head = f"【{KINDS['recall']}】共 {len(entries)} 条"
            await notify_dev(f"{head}\n\n" + "\n\n".join(blocks))
    finally:
        _recall_task = None
        if _recall_pending:
            _recall_task = asyncio.get_running_loop().create_task(_flush_recall())
