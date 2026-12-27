"""链接 / 二维码 / 群号检测：命中后撤回消息，并按次数阶梯禁言、踢黑。

链接规则参考 MT 管理器 Markdown 语法文件里的 urlRegex：
- 带 scheme 的 http(s) / ftp 链接；
- 不带 scheme 的域名 / IPv4（常见 gTLD、任意两位国家域、punycode，可带端口和路径）。
TLD 后不能紧跟标识符字符，避免把 rel.plt 这类文本当成链接；像 main.py 这种
“域名后缀恰好是文件扩展名”的写法也直接放过，避免误伤代码 / 文件名。

二维码用 zxing-cpp 解码（Pillow 读图），图片文字用 RapidOCR 跑 PP-OCRv6 medium 模型
识别后找链接，默认 5 秒超时（ocr.timeout）。medium 模型首次使用时自动下载（约 133MB）。
图片超过 qr.max_bytes、单条消息超过 qr.max_images 张时跳过。群号按
numbers.min_digits ~ max_digits 位识别，且数字前后 16 字内要出现 numbers.keywords
里的词（加群、群号、加我等），避免把普通编号当广告。全程不发送消息，只写 log/ 下的
日志；违规次数持久化在 data/linkqr_counter.db。惩罚阶梯与 FileManage/fm.py 一致：
1 小时 -> 1 天 -> 踢黑。
"""

import asyncio
import base64
import re
import sqlite3
import tempfile
import time
import unicodedata
from pathlib import Path

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from plugin.src.Core.Log import journal
from plugin.src.Core.Log.devlog import duration, log
from plugin.src.Core.Common.forward import iter_forward, normalize
from plugin.src.Core.Common.guard import is_exempt
from plugin.src.Core.Common.names import event_name, fetch_name
from plugin.src.Core.Manage.ops import ops
from plugin.src.Core.Common.workers import run_bounded

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB = DATA / "linkqr_counter.db"

# 第 1 次禁言 1 小时，第 2 次禁言 1 天，第 3 次踢黑（踢出并拒绝再次加群）
STEPS = [60 * 60, 24 * 60 * 60, "ban"]

try:
    import simdjson as _json
except ImportError:  # 部署环境没装 pysimdjson 时退回标准库，规则照常生效
    import json as _json

CONFIG = _json.loads(Path(__file__).with_name("LinkQRs.json").read_text("utf-8"))
LINKS_CFG = CONFIG.get("links") or {}
NUMBERS_CFG = CONFIG.get("numbers") or {}
QR_CFG = CONFIG.get("qr") or {}
OCR_CFG = CONFIG.get("ocr") or {}
LINKS_ON = bool(LINKS_CFG.get("enabled", True))
ALLOW = [
    str(host).strip().lower().strip(".")
    for host in LINKS_CFG.get("allow") or []
    if str(host).strip()
]
NUMBERS_ON = bool(NUMBERS_CFG.get("enabled", True))
NUM_MIN = max(1, int(NUMBERS_CFG.get("min_digits", 8)))
NUM_MAX = max(NUM_MIN, int(NUMBERS_CFG.get("max_digits", 12)))
DEFAULT_NUM_KEYWORDS = (
    "群号", "加群", "进群", "入群", "拉群", "Q群", "QQ群", "企鹅群",
    "加我", "加好友", "加Q", "加QQ", "私聊", "私我", "联系",
    "买挂", "卖挂", "出挂", "代练", "外挂",
)
NUM_KEYWORDS = tuple(
    str(word).lower()
    for word in NUMBERS_CFG.get("keywords", DEFAULT_NUM_KEYWORDS) or []
    if str(word).strip()
)
NUM_WINDOW = 16
QR_ON = bool(QR_CFG.get("enabled", True))
QR_MAX_BYTES = max(0, int(QR_CFG.get("max_bytes", 8 * 1024 * 1024)))
QR_MAX_IMAGES = max(0, int(QR_CFG.get("max_images", 3)))
OCR_ON = bool(OCR_CFG.get("enabled", True)) and LINKS_ON
OCR_TIMEOUT = max(0.1, float(OCR_CFG.get("timeout", 5)))

# 零宽字符：QQ 里常被用来隔开链接关键字
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff"), None)

try:
    import zxingcpp
    from PIL import Image
except Exception:  # 缺依赖或二进制不兼容时只关掉二维码识别，链接识别不受影响
    zxingcpp = None
    Image = None

if QR_ON and zxingcpp is None:
    logger.warning("LinkQRs: 二维码识别不可用（需要 zxing-cpp 和 pillow），已跳过")
    QR_ON = False

_ocr_engine = None
if OCR_ON:
    try:
        from rapidocr import LangDet, LangRec, ModelType, OCRVersion, RapidOCR

        _ocr_engine = RapidOCR(
            params={
                "Det.lang_type": LangDet.CH,
                "Det.model_type": ModelType.MEDIUM,
                "Det.ocr_version": OCRVersion.PPOCRV6,
                "Rec.lang_type": LangRec.CH,
                "Rec.model_type": ModelType.MEDIUM,
                "Rec.ocr_version": OCRVersion.PPOCRV6,
            }
        )
    except Exception as exc:
        logger.warning(f"LinkQRs: OCR 不可用（需要 rapidocr + onnxruntime），已跳过：{exc}")
        OCR_ON = False

# 常见“文件后缀”，用来放过 main.py / app.tar.gz / README.md 这类纯文件名。
# 只对不带路径的裸域名生效：example.com/docs 仍然算链接。
FILE_EXTS = frozenset(
    "py pyc pyo sh bash zsh md rst txt log json jsonl yaml yml toml ini cfg conf xml html htm "
    "css scss less js mjs cjs ts tsx jsx vue svelte php rb pl lua go rs c h cc cpp cxx hpp hh "
    "java kt kts cs swift m mm scala clj ex exs erl hs ml mli fs vb asm o a so dll dylib exe "
    "msi apk ipa deb rpm dmg iso img bin dat db sqlite sqlite3 sql csv tsv xls xlsx doc docx "
    "ppt pptx pdf epub mobi zip rar 7z tar gz tgz bz2 xz zst cab jar war class whl egg lock "
    "tmp bak old orig patch diff env properties gradle pro ttf otf woff woff2 eot svg png jpg "
    "jpeg gif webp bmp ico tif tiff psd mp3 wav flac aac ogg opus m4a mp4 mkv avi mov webm".split()
)

# URL 主体：排除空白、尖括号、引号，以及中文 / 中文标点 / 全角字符。
# 这样 “https://a.com/x，然后” 不会把“然后”吞进链接，日志更干净。
_URL_TAIL = r"[^\s<>\"'\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"

# 直接取自 MT 管理器 Markdown.mtsx 的 urlRegex，做了两点调整：
# 1. \b 换成 ASCII 字符的负向后顾 —— 中文后面紧跟链接也能识别；
# 2. 路径部分同样排除中文，避免把后面的句子并进 URL。
URL_RE = re.compile(
    r"(?i)(?<!@)(?<![a-z0-9._%+-])(?:"
    r"(?:https?|ftp)://" + _URL_TAIL + r"++"
    r"|(?:"
    r"(?:www\d{0,3}\.)?"
    r"(?:(?>(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+)"
    r"(?:com|net|org|edu|gov|mil|int|info|biz|name|pro|app|dev|xyz|top|site|online|store|shop|"
    r"cloud|vip|icu|club|fun|work|art|blog|tech|space|website|live|link|ltd|group|games|today|"
    r"world|life|news|media|email|social|network|digital|studio|design|[a-z]{2}|xn--[a-z0-9-]{2,59})"
    r"(?![a-z0-9_-])|(?:\d{1,3}\.){3}\d{1,3})"
    r"(?::\d{2,5})?(?:[/?#]" + _URL_TAIL + r"*+)?"
    r"))"
)

# 匹配收尾时去掉的标点（半角 / 全角）
_TRIM = ".,;:!?)]}>，。；：！？、）】》」』"

# 群号 / QQ 号：QQ 号段不以 0 开头；前后不能再接数字，避免把更长的单号截一段出来
NUMBER_RE = re.compile(rf"(?<!\d)[1-9]\d{{{NUM_MIN - 1},{NUM_MAX - 1}}}(?!\d)")

matcher = on_message()


def plain(text: str) -> str:
    """全角转半角，去掉零宽字符，避免“．／”之类的写法绕过检测。"""
    text = unicodedata.normalize("NFKC", text)
    return text.translate(_ZERO_WIDTH)


def host_of(url: str) -> str:
    """从 URL 里取出主机名（去端口、用户信息、方括号 IPv6）。"""
    rest = url.split("://", 1)[-1]
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    host = host.rsplit("@", 1)[-1]
    if host.startswith("["):
        host = host.split("]", 1)[0] + "]"
    else:
        host = host.split(":", 1)[0]
    return host.lower().strip(".")


def allowed(url: str) -> bool:
    host = host_of(url)
    return any(host == item or host.endswith("." + item) for item in ALLOW)


def file_like(url: str) -> bool:
    """裸域名但 TLD 是常见文件后缀（main.py、README.md）时判为文件名。"""
    if url.lower().startswith("www."):
        return False
    if any(char in url for char in "/?#:@"):
        return False
    return host_of(url).rsplit(".", 1)[-1] in FILE_EXTS


def find_link(text: str) -> str | None:
    for match in URL_RE.finditer(plain(text)):
        url = match.group(0).rstrip(_TRIM)
        if url and not file_like(url) and not allowed(url):
            return url
    return None


def find_number(text: str) -> str | None:
    text = plain(text)
    lowered = text.lower()
    spans = [match.span() for match in URL_RE.finditer(text)]
    for match in NUMBER_RE.finditer(text):
        if any(start <= match.start() < end for start, end in spans):
            continue
        start, end = match.span()
        around = lowered[max(0, start - NUM_WINDOW): end + NUM_WINDOW]
        if any(keyword in around for keyword in NUM_KEYWORDS):
            return match.group(0)
    return None


def decode_qr(path: Path) -> list[str]:
    """同步解码，放在线程里跑；失败只记 debug，不影响消息处理。"""
    if zxingcpp is None or Image is None:
        return []
    try:
        with Image.open(path) as image:
            results = zxingcpp.read_barcodes(image) or []
        return [
            str(getattr(result, "text", "") or "")
            for result in results
            if "QR" in str(getattr(result, "format", "")).upper()
        ]
    except Exception as exc:
        logger.debug(f"LinkQRs: 二维码解码失败 {path}: {exc}")
        return []


def to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def short(text: str, limit: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def fetch_image(bot: Bot, data: dict) -> tuple[Path | None, bool]:
    """把图片段落落成本地文件；第二个返回值表示是否是临时文件（需要删）。"""
    file = str(data.get("file") or data.get("url") or "").strip()
    if not file:
        return None, False
    try:
        resp = await bot.call_api("get_image", file=file)
    except Exception as exc:
        logger.debug(f"LinkQRs: get_image 失败 {file!r}: {exc}")
        return None, False
    if isinstance(resp, str):
        resp = {"file": resp}
    elif not isinstance(resp, dict):
        resp = {}
    local = str((resp or {}).get("file") or "").strip()
    if local.startswith("file://"):
        local = local[7:]
    if local.startswith("base64://"):
        raw = local[9:]
        try:
            payload = base64.b64decode(raw + "=" * (-len(raw) % 4))
        except Exception:
            return None, False
        try:
            with tempfile.NamedTemporaryFile(delete=False, prefix="linkqr_", suffix=".img") as tmp:
                tmp.write(payload)
                return Path(tmp.name), True
        except OSError:
            return None, False
    if not local:
        return None, False
    path = Path(local)
    return (path, False) if path.is_file() else (None, False)


def ocr_text(path: Path) -> str:
    """同步识别，放在线程里跑；返回空串表示没识别到文字。"""
    if _ocr_engine is None:
        return ""
    try:
        result = _ocr_engine(str(path))
        items = getattr(result, "txts", None) or []
        lines = []
        for item in items:
            text = item[0] if isinstance(item, (list, tuple)) else item
            if text:
                lines.append(str(text))
        return "\n".join(lines)
    except Exception as exc:
        logger.debug(f"LinkQRs: OCR 失败 {path}: {exc}")
        return ""


async def inspect_image(bot: Bot, data: dict) -> tuple[str, str] | None:
    """返回 ("二维码", 内容) 或 ("图片链接", 链接)，都没命中返回 None。"""
    known = to_int(data.get("file_size") or data.get("size"))
    if QR_MAX_BYTES and known > QR_MAX_BYTES:
        return None
    started = time.monotonic()
    path, temp = await fetch_image(bot, data)
    if path is None:
        return None
    try:
        if QR_MAX_BYTES and path.stat().st_size > QR_MAX_BYTES:
            return None
        if QR_ON:
            texts = await asyncio.to_thread(decode_qr, path)
            if texts:
                return ("二维码", texts[0] or "（无文本）")
        if OCR_ON:
            remaining = OCR_TIMEOUT - (time.monotonic() - started)
            if remaining <= 0:
                return None
            try:
                text = await asyncio.wait_for(asyncio.to_thread(ocr_text, path), remaining)
            except TimeoutError:
                logger.debug(f"LinkQRs: OCR 超时 {path}")
                return None
            link = find_link(text)
            if link:
                return ("图片链接", link)
    except OSError:
        return None
    finally:
        if temp:
            path.unlink(missing_ok=True)
    return None


async def scan_images(bot: Bot, segments, budget: list[int]) -> tuple[str, str] | None:
    images = []
    for seg in segments:
        if budget[0] <= 0:
            break
        if seg["type"] != "image":
            continue
        budget[0] -= 1
        images.append(seg["data"])
    if not images:
        return None
    hits = await run_bounded(images, lambda data: inspect_image(bot, data))
    return next((hit for hit in hits if hit is not None), None)


def text_of(segments) -> str:
    return "".join(str(seg["data"].get("text", "")) for seg in segments if seg["type"] == "text")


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

    hit: tuple[str, str] | None = None
    budget = [QR_MAX_IMAGES]
    outer = normalize(event.message)

    if LINKS_ON:
        url = find_link(event.get_plaintext())
        if url:
            hit = ("链接", url)
    if hit is None and NUMBERS_ON:
        number = find_number(event.get_plaintext())
        if number:
            hit = ("群号", number)
    if hit is None and (QR_ON or OCR_ON) and budget[0] > 0:
        found = await scan_images(bot, outer, budget)
        if found:
            hit = found
    if hit is None:
        async for segments in iter_forward(bot, event.message):
            if LINKS_ON:
                url = find_link(text_of(segments))
                if url:
                    hit = ("转发中的链接", url)
                    break
            if NUMBERS_ON:
                number = find_number(text_of(segments))
                if number:
                    hit = ("转发中的群号", number)
                    break
            if (QR_ON or OCR_ON) and budget[0] > 0:
                found = await scan_images(bot, segments, budget)
                if found:
                    kind, detail = found
                    hit = (f"转发中的{kind}", detail)
                    break

    if hit is None:
        return
    kind, detail = hit
    journal.trigger(event, kind, f"“{short(detail)}”")
    name = event_name(event) or await fetch_name(bot, event.group_id, event.user_id)
    recalled = await ops.recall(bot, event.message_id)
    log(
        "recall",
        f"{event.group_id} {event.user_id} 撤回 {event.message_id} {kind} “{short(detail)}”"
        + ("" if recalled else "，撤回失败"),
    )
    await punish(bot, event.group_id, event.user_id, f"{kind} “{short(detail)}”", name, source=event)
