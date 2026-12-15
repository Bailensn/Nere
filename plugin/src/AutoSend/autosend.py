"""关键词自动回复：群聊 / 私聊均可触发，每个会话每人每 15 秒只回复一次，命中第一条规则就发送对应回复。"""

import re
import time
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import MessageEvent
from nonebot.log import logger

try:
    import simdjson as _json
except ImportError:
    import json as _json

# keyword.json 格式：[{"keyword": 文本或正则, "reply": 文本, "regex": false, "greedy": true}]
# greedy: true 时消息包含即可（正则用 search），false 时整条消息必须匹配（fullmatch）
RULES: list[tuple[re.Pattern, str, bool]] = []
for rule in _json.loads(Path(__file__).with_name("keyword.json").read_text("utf-8")):
    keyword, reply = rule.get("keyword"), rule.get("reply")
    if not isinstance(keyword, str) or not keyword or not isinstance(reply, str) or not reply:
        continue
    try:
        pattern = re.compile(keyword if rule.get("regex") else re.escape(keyword))
    except re.error as exc:
        logger.warning(f"AutoSend: 正则无效，已跳过 {keyword!r}：{exc}")
        continue
    RULES.append((pattern, reply, bool(rule.get("greedy", True))))

matcher = on_message()
COOLDOWN = 15  # 秒：每个（会话, QQ）的触发冷却
LAST: dict[tuple[str, int], float] = {}


def find_reply(text: str) -> str | None:
    for pattern, reply, greedy in RULES:
        if pattern.search(text) if greedy else pattern.fullmatch(text):
            return reply
    return None


@matcher.handle()
async def _(event: MessageEvent):
    if event.user_id == event.self_id:
        return
    reply = find_reply(event.get_plaintext())
    if not reply:
        return
    now = time.monotonic()
    key = (event.get_session_id(), event.user_id)
    last = LAST.get(key)
    if last is not None and now - last < COOLDOWN:
        return
    LAST[key] = now
    await matcher.send(reply)
