"""把违规原消息渲染成带头像的 QQ 群消息截图（PNG），供日志附图。"""

import asyncio
import base64
import io
import re
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT = Path(__file__).with_name("fonts") / "NereSansSC-Regular.otf"
AVATAR_URL = "https://q.qlogo.cn/g?b=qq&nk={}&s=640"
BG, BUBBLE, BORDER = "#F7F8FA", "#FFFFFF", "#E6E8EC"
TEXT, NAME, MUTED, MENTION, BADGE = "#111827", "#6B7280", "#6B7280", "#2563EB", "#2BC7B4"
W, PAD, AVATAR_SIZE, GAP = 760, 24, 96, 18
BUBBLE_MAX = W - PAD * 2 - AVATAR_SIZE - GAP
PADX, PADY, LINE = 22, 18, 44
TEXT_SIZE, NAME_SIZE, BADGE_SIZE = 30, 25, 20
HEADER_H, BLOCK_GAP = 36, 8
IMAGE_MAX_W, IMAGE_MAX_H = 480, 560
FETCH_TIMEOUT = 3
MAX_IMAGES = 6
MAX_FORWARD = 4
_NO_START = set("，。！？；：、）》】」』”’…,.!?;:)]}")
_NO_END = set("（《【「『“‘([{")
_EMOJI = re.compile("[\U0001f000-\U0001faff\ufe0f\u200d\u20e3]+")
_AVATAR_CACHE: dict[int, tuple[float, bytes]] = {}
AVATAR_TTL = 3600


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _clean(text) -> str:
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "".join(ch for ch in text if ch == "\n" or (ch >= " " and ch != "\x7f"))
    text = _EMOJI.sub("[表情]", text)
    return re.sub(r"(?:\[表情\])+", "[表情]", text)


def _segments(message) -> list[tuple[str, dict]]:
    if isinstance(message, str):
        return [("text", {"text": message})]
    out = []
    for seg in message or []:
        if isinstance(seg, dict):
            out.append((str(seg.get("type") or ""), seg.get("data") or {}))
        elif hasattr(seg, "type"):
            out.append((str(seg.type), getattr(seg, "data", None) or {}))
    return out


def _sender_name(event) -> str:
    sender = getattr(event, "sender", None)
    if isinstance(sender, dict):
        return str(sender.get("card") or sender.get("nickname") or "").strip()
    return str(getattr(sender, "card", "") or getattr(sender, "nickname", "") or "").strip()


def _member_name(info: dict, fallback: str = "") -> str:
    return str(info.get("card") or info.get("nickname") or fallback or "").strip()


def _level(info: dict) -> str:
    for key in ("level", "qq_level"):
        value = str(info.get(key) or "").strip()
        if value and value.isdigit() and int(value) > 0:
            return f"LV{int(value)}"
        if value and not value.isdigit():
            return value if value.upper().startswith("LV") else f"LV{value}"
    return ""


def _download(url: str) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            data = resp.read(8 * 1024 * 1024 + 1)
        return data if len(data) <= 8 * 1024 * 1024 else None
    except Exception:
        return None


async def _get(url: str) -> bytes | None:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_download, url), FETCH_TIMEOUT + 1)
    except Exception:
        return None


async def _avatar(qq: int) -> bytes | None:
    cached = _AVATAR_CACHE.get(qq)
    if cached and time.time() - cached[0] < AVATAR_TTL:
        return cached[1]
    raw = await _get(AVATAR_URL.format(qq))
    if raw:
        if len(_AVATAR_CACHE) > 500:
            _AVATAR_CACHE.clear()
        _AVATAR_CACHE[qq] = (time.time(), raw)
    return raw


async def avatar(qq: int) -> bytes | None:
    """取 QQ 头像；失败返回 None。"""
    return await _avatar(qq)


async def _member(bot, group_id: int, qq: int) -> dict:
    if not (bot and group_id and qq):
        return {}
    for extra in ({"no_cache": True}, {}):
        try:
            info = await bot.call_api("get_group_member_info", group_id=group_id, user_id=qq, **extra)
        except Exception:
            continue
        if isinstance(info, dict):
            return info
    return {}


async def _at_name(bot, group_id: int, qq: str) -> str:
    if qq == "all":
        return "@全体成员"
    target = _int(qq)
    name = _member_name(await _member(bot, group_id, target)) if target else ""
    return "@" + (name or qq)


async def _image_data(bot, data: dict) -> bytes | None:
    for value in (data.get("url"), data.get("file")):
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            raw = await _get(value)
            if raw:
                return raw
        if isinstance(value, str) and value.startswith("file://"):
            try:
                return await asyncio.to_thread(Path(value[7:]).read_bytes)
            except Exception:
                pass
        if isinstance(value, str) and Path(value).is_file():
            try:
                return await asyncio.to_thread(Path(value).read_bytes)
            except Exception:
                pass
    file = data.get("file")
    if file:
        try:
            info = await bot.call_api("get_image", file=file)
        except Exception:
            info = None
        if isinstance(info, dict):
            url = str(info.get("url") or "")
            if url.startswith(("http://", "https://")):
                raw = await _get(url)
                if raw:
                    return raw
            path = str(info.get("file") or "")
            if path:
                try:
                    return await asyncio.to_thread(Path(path).read_bytes)
                except Exception:
                    pass
            b64 = str(info.get("base64") or "")
            if b64:
                try:
                    return base64.b64decode(b64)
                except Exception:
                    pass
    return None


def _load_image(raw) -> Image.Image | None:
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.seek(0)
            return image.convert("RGBA")
    except Exception:
        return None


def _preview_text(segs) -> str:
    parts = []
    for kind, data in segs:
        if kind == "text":
            parts.append(str(data.get("text") or ""))
        elif kind == "at":
            parts.append("@" + str(data.get("qq") or ""))
        elif kind == "image":
            parts.append("[图片]")
        elif kind in ("face", "mface"):
            parts.append("[表情]")
        elif kind == "file":
            parts.append(f"[文件] {data.get('file_name') or data.get('name') or ''}".rstrip())
        elif kind in ("forward", "node"):
            parts.append("[聊天记录]")
    text = _clean("".join(parts)).replace("\n", " ").strip()
    return text if len(text) <= 80 else text[:79] + "…"


async def _forward_preview(bot, data: dict) -> list[str]:
    nodes = data.get("content")
    if not nodes:
        forward_id = str(data.get("id") or "")
        if not forward_id:
            return []
        try:
            resp = await bot.call_api("get_forward_msg", id=forward_id)
        except Exception:
            return []
        nodes = resp.get("messages") or resp.get("message") if isinstance(resp, dict) else resp
    if not isinstance(nodes, list):
        return []
    lines = []
    for node in nodes[:MAX_FORWARD]:
        if not isinstance(node, dict):
            continue
        if node.get("type") == "node":
            info = node.get("data") or {}
            content = info.get("content") or info.get("message")
            sender = info.get("nickname") or info.get("name") or ""
        else:
            content = node.get("content") if "content" in node else node.get("message")
            sender_info = node.get("sender") if isinstance(node.get("sender"), dict) else {}
            sender = sender_info.get("card") or sender_info.get("nickname") or node.get("nickname") or ""
        text = _preview_text(_segments(content))
        if text:
            head = str(sender).strip()
            lines.append(f"{head}：{text}" if head else text)
    if len(nodes) > MAX_FORWARD:
        lines.append("…")
    return lines


def _file_info(obj) -> tuple[str, int]:
    if isinstance(obj, dict):
        return str(obj.get("file_name") or obj.get("file") or obj.get("name") or ""), _int(
            obj.get("file_size") or obj.get("size")
        )
    return str(getattr(obj, "name", "") or ""), _int(getattr(obj, "size", 0))


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def _font(size: int):
    return ImageFont.truetype(str(FONT), size)


def _clean_name(name: str) -> str:
    return _EMOJI.sub("", name or "").strip() or "未知"


def _clip(text: str, font, max_w: float) -> str:
    if font.getlength(text) <= max_w:
        return text
    out = ""
    for ch in text:
        if font.getlength(out + ch + "…") > max_w:
            break
        out += ch
    return out + "…"


def _split(text: str) -> list[str]:
    """按行内块切分：英文 / 链接保持整词，@昵称 连在一起，中文逐字。"""
    out: list[str] = []
    word = ""
    at = False
    for ch in text:
        if at:
            if ch == "\n" or ch.isspace():
                out.append(word)
                word, at = "", False
                out.append(ch)
            else:
                word += ch
            continue
        if ch == "@":
            if word:
                out.append(word)
            word, at = "@", True
        elif ch != "\n" and ch.isascii() and not ch.isspace():
            word += ch
        else:
            if word:
                out.append(word)
                word = ""
            out.append(ch)
    if word:
        out.append(word)
    return out


def _merge(runs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for text, color in runs:
        if out and out[-1][1] == color:
            out[-1] = (out[-1][0] + text, color)
        else:
            out.append((text, color))
    return out


def _wrap(tokens: list[tuple[str, str]], font, max_w: float) -> list[list[tuple[str, str]]]:
    lines: list[list[tuple[str, str]]] = []
    line: list[tuple[str, str]] = []
    width = 0.0

    def push():
        nonlocal line, width
        lines.append(_merge(line))
        line, width = [], 0.0

    def add(text: str, color: str):
        nonlocal width
        line.append((text, color))
        width += font.getlength(text)

    for text, color in tokens:
        for tok in _split(text):
            if tok == "\n":
                push()
                continue
            w = font.getlength(tok)
            if tok.isspace():
                if line and width + w <= max_w:
                    add(tok, color)
                elif line:
                    push()
                continue
            if line and width + w > max_w:
                carried = []
                # 行尾不放标点、行首不放左括号：把相邻字符一起带到下一行
                if (tok in _NO_START or line[-1][0] in _NO_END) and len(line) > 1:
                    last = line.pop()
                    width -= font.getlength(last[0])
                    if font.getlength(last[0]) <= max_w / 2:
                        carried = [last]
                    else:
                        line.append(last)
                        width += font.getlength(last[0])
                push()
                for prev, prev_color in carried:
                    add(prev, prev_color)
            if w > max_w:
                for ch in tok:
                    cw = font.getlength(ch)
                    if line and width + cw > max_w:
                        push()
                    add(ch, color)
            else:
                add(tok, color)
    push()
    while len(lines) > 1 and not lines[-1]:
        lines.pop()
    return lines


def _fit(image: Image.Image, max_w: int) -> Image.Image:
    w, h = image.size
    scale = min(1.0, max_w / w if w else 1.0, IMAGE_MAX_H / h if h else 1.0)
    if scale < 1.0:
        image = image.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    return image


def _blocks(prepared, font) -> list[tuple[str, object]]:
    max_w = BUBBLE_MAX - PADX * 2
    blocks: list[tuple[str, object]] = []
    tokens: list[tuple[str, str]] = []

    def flush():
        nonlocal tokens
        if tokens:
            blocks.append(("text", _wrap(tokens, font, max_w)))
            tokens = []

    for kind, value in prepared:
        if kind in ("text", "mention", "muted"):
            text = _clean(value)
            if text:
                color = MENTION if kind == "mention" else MUTED if kind == "muted" else TEXT
                tokens.append((text, color))
        elif kind == "image":
            flush()
            blocks.append(("image", _fit(value, max_w)))
    flush()
    if not blocks:
        blocks.append(("text", [[("", TEXT)]]))
    return blocks


def _avatar_image(raw, name: str, qq: int) -> Image.Image:
    size = AVATAR_SIZE
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    if raw:
        image = _load_image(raw)
        if image is not None:
            image = image.convert("RGB").resize((size, size), Image.LANCZOS)
            out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            out.paste(image, (0, 0), mask)
            return out
    colors = ("#5B8DEF", "#7C6FE8", "#E06C75", "#43B581", "#E5A54B", "#4FB3BF")
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(out)
    draw.ellipse((0, 0, size - 1, size - 1), fill=colors[abs(qq) % len(colors)])
    draw.text((size // 2, size // 2), name[:1] or "?", font=_font(44), fill="#FFFFFF", anchor="mm")
    return out


def _draw(name: str, level: str, avatar_raw, qq: int, prepared) -> bytes:
    font, name_font, badge_font = _font(TEXT_SIZE), _font(NAME_SIZE), _font(BADGE_SIZE)
    name = _clean_name(name)
    blocks = _blocks(prepared, font)
    widths = []
    for kind, value in blocks:
        if kind == "text":
            widths.extend(sum(font.getlength(run) for run, _ in line) for line in value)
        else:
            widths.append(value.width)
    bubble_w = int(min(BUBBLE_MAX, max(120, max(widths, default=0) + PADX * 2)))
    heights = [len(value) * LINE if kind == "text" else value.height for kind, value in blocks]
    bubble_h = PADY * 2 + sum(heights) + BLOCK_GAP * (len(blocks) - 1)
    bx = PAD + AVATAR_SIZE + GAP
    bubble_y = PAD + HEADER_H + 12
    height = max(PAD + AVATAR_SIZE, bubble_y + bubble_h) + PAD
    canvas = Image.new("RGB", (W, height), BG)
    draw = ImageDraw.Draw(canvas)

    avatar = _avatar_image(avatar_raw, name, qq)
    canvas.paste(avatar, (PAD, PAD), avatar)

    hx = bx
    if level:
        badge_w = int(badge_font.getlength(level)) + 22
        badge_h = 34
        badge_y = PAD + (HEADER_H - badge_h) // 2
        draw.rounded_rectangle((hx, badge_y, hx + badge_w, badge_y + badge_h), radius=17, fill=BADGE)
        draw.text((hx + badge_w / 2, badge_y + badge_h / 2), level, font=badge_font, fill="#FFFFFF", anchor="mm")
        hx += badge_w + 10
    draw.text((hx, PAD + HEADER_H // 2), _clip(name, name_font, W - PAD - hx), font=name_font, fill=NAME, anchor="lm")

    draw.rounded_rectangle(
        (bx, bubble_y, bx + bubble_w, bubble_y + bubble_h),
        radius=18,
        fill=BUBBLE,
        outline=BORDER,
        width=1,
    )
    y = bubble_y + PADY
    for kind, value in blocks:
        if kind == "text":
            for line in value:
                x = bx + PADX
                for run, color in line:
                    draw.text((x, y), run, font=font, fill=color, anchor="la")
                    x += font.getlength(run)
                y += LINE
        else:
            canvas.paste(value, (bx + PADX, y), value)
            y += value.height
        y += BLOCK_GAP
    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


async def capture(bot, event) -> tuple[bytes, list[bytes]] | None:
    """把一条群消息或群文件上传通知渲染成 PNG，并返回原消息里的原图；无法渲染时返回 None。"""
    if bot is None or not FONT.exists():
        return None
    group_id = _int(getattr(event, "group_id", 0))
    user_id = _int(getattr(event, "user_id", 0)) or _int(
        getattr(getattr(event, "sender", None), "user_id", 0)
    )
    if not group_id or not user_id:
        return None
    message = getattr(event, "message", None)
    upload = getattr(event, "file", None) if message is None else None
    sender_fallback = _sender_name(event)

    member_task = _member(bot, group_id, user_id)
    avatar_task = _avatar(user_id)
    jobs = []
    items = []
    image_jobs = []
    image_count = 0
    for kind, data in _segments(message):
        if kind == "text":
            items.append(("text", data.get("text") or ""))
        elif kind == "at":
            jobs.append(_at_name(bot, group_id, str(data.get("qq") or "")))
            items.append(("mention", len(jobs) - 1))
        elif kind == "image":
            if image_count >= MAX_IMAGES:
                items.append(("text", "[图片]"))
            else:
                image_count += 1
                jobs.append(_image_data(bot, data))
                index = len(jobs) - 1
                items.append(("image", index))
                image_jobs.append(index)
        elif kind == "forward":
            jobs.append(_forward_preview(bot, data))
            items.append(("forward", len(jobs) - 1))
        elif kind == "file":
            items.append(("file", *_file_info(data)))
        elif kind in ("face", "mface"):
            items.append(("text", "[表情]"))
        elif kind == "record":
            items.append(("text", "[语音]"))
        elif kind == "video":
            items.append(("text", "[视频]"))
        elif kind in ("json", "xml", "markdown"):
            items.append(("text", "[卡片消息]"))
        elif kind == "location":
            items.append(("text", "[位置]"))
        elif kind == "contact":
            items.append(("text", "[名片]"))
        elif kind == "music":
            items.append(("text", "[音乐]"))
    if upload is not None:
        items = [("upload", *_file_info(upload))]
    if not items:
        items = [("text", "[消息]")]

    results = await asyncio.gather(member_task, avatar_task, *jobs, return_exceptions=True)
    info = results[0] if isinstance(results[0], dict) else {}
    avatar_raw = results[1] if isinstance(results[1], bytes) else None
    job_results = results[2:]
    originals = [raw for raw in (job_results[i] for i in image_jobs) if isinstance(raw, bytes) and raw]
    name = _member_name(info) or sender_fallback or "未知"

    prepared = []
    for item in items:
        kind = item[0]
        if kind == "text":
            prepared.append(("text", item[1]))
        elif kind == "mention":
            value = job_results[item[1]]
            prepared.append(("mention", value if isinstance(value, str) else "@未知"))
        elif kind == "image":
            image = _load_image(job_results[item[1]])
            prepared.append(("image", image) if image is not None else ("text", "[图片]"))
        elif kind == "forward":
            lines = job_results[item[1]]
            if isinstance(lines, list) and lines:
                prepared.append(("muted", "聊天记录\n"))
                prepared.append(("text", "\n".join(lines)))
            else:
                prepared.append(("text", "[合并转发消息]"))
        elif kind in ("file", "upload"):
            file_name, size = item[1], item[2]
            detail = file_name or "未命名"
            if size:
                detail += f" ({_human_size(size)})"
            if kind == "upload":
                prepared.append(("muted", "上传了群文件\n"))
                prepared.append(("text", detail))
            else:
                prepared.append(("text", f"[文件] {detail}"))
    image = await asyncio.to_thread(_draw, name, _level(info), avatar_raw, user_id, prepared)
    return image, originals
