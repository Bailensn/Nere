"""统一日志：写 log/<kind>.log，并同步到开发群；撤回日志每 5 秒合并发送一次。"""

import asyncio
from datetime import datetime
from pathlib import Path

from plugin.src.Core.dev import dev_group_id, notify_dev

LOG = Path(__file__).resolve().parents[3] / "log"
LOG.mkdir(exist_ok=True)

KINDS = {"recall": "撤回", "kick": "踢出", "ban": "黑名单", "mute": "禁言"}
RECALL_WINDOW = 5.0  # 秒：撤回日志合并发送窗口
_recall_pending: list[tuple[datetime, str]] = []
_recall_task: asyncio.Task | None = None


def _stamp(when: datetime) -> str:
    return f"{when:%m-%d %H:%M:%S}"


def _details(text: str) -> str:
    group, _, rest = text.partition(" ")
    qq, _, body = rest.partition(" ")
    if group.isdigit() and qq.isdigit() and body:
        return f"群 {group}\nQQ {qq}\n\n{body}"
    return text


def log(kind: str, text: str):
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
        _recall_pending.append((now, text))
        if _recall_task is None or _recall_task.done() or _recall_task.get_loop() is not loop:
            _recall_task = loop.create_task(_flush_recall())
    else:
        line = f"【{KINDS.get(kind, kind)}】{_stamp(now)}\n\n{_details(text)}"
        loop.create_task(notify_dev(line))


async def _flush_recall():
    global _recall_task
    await asyncio.sleep(RECALL_WINDOW)
    entries, _recall_pending[:] = _recall_pending[:], []
    try:
        if entries:
            blocks = []
            for i, (when, text) in enumerate(entries, 1):
                block = [f"{i}. {_stamp(when)}"]
                block += [f"   {line}" if line else "" for line in _details(text).splitlines()]
                blocks.append("\n".join(block))
            head = f"【{KINDS['recall']}】共 {len(entries)} 条"
            await notify_dev(f"{head}\n\n" + "\n\n".join(blocks))
    finally:
        _recall_task = None
        if _recall_pending:
            _recall_task = asyncio.get_running_loop().create_task(_flush_recall())
