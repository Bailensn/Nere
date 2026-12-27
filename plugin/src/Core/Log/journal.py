"""总体日志：按天写 log/daily/YYYY-MM-DD.log，记录事件、操作、接口、后台任务与进度。"""

import time
from pathlib import Path

import nonebot
from nonebot.adapters import Bot, Event
from nonebot.log import logger
from nonebot.message import event_postprocessor, event_preprocessor

ROOT = Path(__file__).resolve().parents[4]
DIR = ROOT / "log" / "daily"
DIR.mkdir(parents=True, exist_ok=True)

try:
    logger.level("JOURNAL")
except ValueError:
    logger.level("JOURNAL", no=1, color="<cyan>")


def _keep(record) -> bool:
    """总体日志收 JOURNAL 与 WARNING 以上；INFO 只收非事件派发流水。"""
    if record["level"].name == "JOURNAL" or record["level"].no >= 30:
        return True
    return record["level"].no >= 20 and not str(record["name"]).startswith(
        "nonebot.message"
    )


logger.add(
    str(DIR / "{time:YYYY-MM-DD}.log"),
    level=1,
    filter=_keep,
    format="{time:YYYY-MM-DD HH:mm:ss} [{level}] {message}",
    encoding="utf-8",
    rotation="00:00",
    diagnose=False,
)

_started: dict[int, float] = {}


def _flat(value, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def log(kind: str, text: str):
    try:
        logger.log("JOURNAL", f"[{kind}] {_flat(text, 2000)}")
    except Exception as exc:
        logger.warning(f"总体日志写入失败：{exc}")


def _kind(event) -> str:
    getter = getattr(event, "get_type", None)
    try:
        return str(getter() if callable(getter) else getattr(event, "type", "") or "")
    except Exception:
        return ""


def _name(event) -> str:
    sender = getattr(event, "sender", None)
    return str(
        getattr(sender, "card", None) or getattr(sender, "nickname", None) or ""
    ).strip()


def _where(event) -> str:
    group = getattr(event, "group_id", None)
    uid = getattr(event, "user_id", None)
    name = _name(event)
    who = f"{name or '未知'}({uid})" if uid is not None else (name or "未知")
    if group:
        return f"群 {group} {who}"
    if uid is not None:
        return f"私聊 {who}"
    try:
        return str(event.get_session_id() or "-")
    except Exception:
        return "-"


def _segments(event) -> str:
    message = getattr(event, "message", None)
    if message is None or isinstance(message, str):
        return ""
    kinds = []
    try:
        for seg in message:
            kind = seg.get("type") if isinstance(seg, dict) else getattr(seg, "type", None)
            if kind:
                kinds.append(str(kind))
    except Exception:
        return ""
    return ",".join(kinds)


def _content(event) -> str:
    getter = getattr(event, "get_plaintext", None)
    if callable(getter):
        try:
            text = str(getter() or "")
        except Exception:
            text = ""
        if text.strip():
            return f"消息“{_flat(text, 200)}”"
    file = getattr(event, "file", None)
    if file is not None:
        name = getattr(file, "name", None)
        size = getattr(file, "size", None)
        if name:
            return f"文件“{name}”" + (f"({size}B)" if size is not None else "")
    sub_type = getattr(event, "sub_type", None)
    return f"子类型 {sub_type}" if sub_type else ""


def _line(event) -> str:
    getter = getattr(event, "get_event_name", None)
    try:
        event_name = str(getter() if callable(getter) else type(event).__name__)
    except Exception:
        event_name = type(event).__name__
    parts = [event_name, _where(event)]
    content = _content(event)
    if content:
        parts.append(content)
    segments = _segments(event)
    if segments:
        parts.append(f"段[{segments}]")
    message_id = getattr(event, "message_id", None)
    if message_id is not None:
        parts.append(f"消息ID {message_id}")
    return " | ".join(parts)


def trigger(event, label: str, detail: str = ""):
    parts = [label, _where(event)]
    if detail:
        parts.append(_flat(detail, 500))
    log("触发", " | ".join(parts))


@event_preprocessor
async def _received(bot: Bot, event: Event):
    if _kind(event) == "meta_event":
        return
    try:
        _started[id(event)] = time.monotonic()
        log("事件", _line(event))
    except Exception as exc:
        logger.warning(f"记录事件日志失败：{exc}")


@event_postprocessor
async def _finished(bot: Bot, event: Event):
    if _kind(event) == "meta_event":
        return
    try:
        started = _started.pop(id(event), None)
        elapsed = f"{1000 * (time.monotonic() - started):.0f}ms" if started else "?"
        log("事件完成", f"{_where(event)} | 耗时 {elapsed}")
    except Exception as exc:
        logger.warning(f"记录事件日志失败：{exc}")


def _brief(value, limit: int = 80) -> str:
    if isinstance(value, str):
        if value.startswith("base64://"):
            return f"base64({len(value)})"
        return _flat(value, limit)
    if isinstance(value, dict):
        items = list(value.items())[:5]
        text = " ".join(f"{key}={_brief(item, 30)}" for key, item in items)
        return "{" + _flat(text, limit) + "}"
    if isinstance(value, (list, tuple, set)):
        return f"[{len(value)}项]"
    return _flat(value, limit)


def _outgoing(message) -> str:
    if isinstance(message, str):
        return _flat(message, 160)
    parts = []
    try:
        for seg in message or []:
            if isinstance(seg, dict):
                kind, data = seg.get("type"), seg.get("data")
            else:
                kind, data = getattr(seg, "type", None), getattr(seg, "data", None)
            data = data if isinstance(data, dict) else {}
            if kind == "text":
                parts.append(str(data.get("text", "")))
            elif kind == "image":
                parts.append("[图片]")
            elif kind == "at":
                parts.append("@" + str(data.get("qq", "")))
            elif kind:
                parts.append(f"[{kind}]")
    except Exception:
        return _brief(message)
    return _flat("".join(parts), 160)


def _api_data(data) -> str:
    parts = []
    for key, value in (data or {}).items():
        if key == "message":
            shown = _outgoing(value)
        elif key == "messages":
            shown = f"[{len(value)}项]" if hasattr(value, "__len__") else "?"
        else:
            shown = _brief(value)
        parts.append(f"{key}={shown}")
    return _flat(" ".join(parts), 600)


def _api_result(value) -> str:
    if isinstance(value, dict):
        keys = ("message_id", "forward_id", "res_id", "file_id", "busid", "status", "retcode")
        picked = [f"{key}={_brief(value[key], 30)}" for key in keys if key in value]
        picked += [
            f"{key}=[{len(item)}项]"
            for key, item in value.items()
            if isinstance(item, (list, tuple, set))
        ]
        return " ".join(picked) if picked else f"dict({len(value)})"
    if isinstance(value, (list, tuple, set)):
        return f"list({len(value)})"
    return _brief(value)


@Bot.on_called_api
async def _called(bot, exception, api, data, result):
    try:
        if exception is not None:
            detail = f"失败 {type(exception).__name__}: {_flat(exception, 120)}"
        else:
            detail = f"成功 {_api_result(result)}"
        log("接口", f"{api} {_api_data(data)} -> {detail}")
    except Exception as exc:
        logger.warning(f"记录接口日志失败：{exc}")


driver = nonebot.get_driver()


@driver.on_startup
async def _startup():
    log("系统", "Bot 启动")


@driver.on_shutdown
async def _shutdown():
    log("系统", "Bot 停止")


@driver.on_bot_connect
async def _connect(bot: Bot):
    log("系统", f"Bot 连接：{bot.self_id}")


@driver.on_bot_disconnect
async def _disconnect(bot: Bot):
    log("系统", f"Bot 断开：{bot.self_id}")
