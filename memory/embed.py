"""智谱 embedding（memoryd 版）—— 线程模型 + 标准库 urllib。

为什么自己写一份：插件那份用 aiohttp，是因为它跑在 asyncio 事件循环里。
memoryd 是线程模型，为了调一个 HTTP 接口把整条事件循环拖进来不值当；
宿主 python 也没有 aiohttp。语义照抄插件 `_embed_texts`：同一模型、
同一 batch 形状、失败进 10 分钟冷却（冷却期直接返回空，不再白打请求）。

口径上唯一要守的：**同一句话、同一个模型，返回的向量必须和门那边一致**，
否则搬过来的「上次那次 / 相关记忆」两块算出来就和门不一样——那两块正是靠余弦挑的。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

_V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _V2 not in sys.path:
    sys.path.append(_V2)
import settings as v2settings  # noqa: E402

from log import log

URL = os.getenv("MEM_EMBED_URL", v2settings.embed_url())
MODEL = os.getenv("MEM_EMBED_MODEL", v2settings.embed_model())
TIMEOUT = float(os.getenv("MEM_EMBED_TIMEOUT", "20"))
COOLDOWN_S = float(os.getenv("MEM_EMBED_COOLDOWN", "600"))

# 门那边密钥的两个来源，顺序也一致：secret.json 优先，其次插件 config.json 的 secretary.api_key
SECRET_FILE = os.getenv(
    "MEM_SECRET_FILE",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "secret.json"),
)
PLUGIN_CFG = os.getenv(
    "MEM_PLUGIN_CFG",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "config.json"),
)

_block_until = 0.0
_last_key_read = (0.0, "")


def api_key() -> str:
    """每次读盘（1 秒缓存）：密钥换了不用重启 memoryd。"""
    global _last_key_read
    ts, cached = _last_key_read
    if time.time() - ts < 1.0:
        return cached
    key = ""
    try:
        with open(SECRET_FILE, encoding="utf-8") as fh:
            key = str((json.load(fh) or {}).get("zhipu_api_key") or "").strip()
    except Exception:  # noqa: BLE001
        key = ""
    if not key:
        try:
            with open(PLUGIN_CFG, encoding="utf-8") as fh:
                sec = (json.load(fh) or {}).get("secretary") or {}
            key = str(sec.get("api_key") or "").strip()
        except Exception:  # noqa: BLE001
            key = ""
    _last_key_read = (time.time(), key)
    return key


def embed(texts: list[str], timeout: float | None = None,
          cool: bool = True) -> list[list[float]]:
    """批量取向量；不可用时返回 []（调用方退回纯关键词），并进冷却。

    `timeout`/`cool`（12-06）：注入和回忆都在这一轮的延迟里，一次慢请求能让整轮
    多出十秒（实测 situation 11.5s）。给"这条路径等不起"的调用方一个短超时，
    并且**不因为一次超时就冷却十分钟**——否则慢一次，语义检索整段哑掉。
    """
    global _block_until
    items = [str(t) for t in (texts or []) if str(t).strip()]
    if not items:
        return []
    if time.time() < _block_until:
        return []
    key = api_key()
    if not key:
        log("warn", "embed 无 key", file=SECRET_FILE)
        return []
    body = json.dumps({"model": MODEL, "input": items}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        URL, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or TIMEOUT)) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") or []
        vecs = [d.get("embedding") for d in data]
        if not vecs or any(v is None for v in vecs):
            raise ValueError("response has no embedding")
        return vecs
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8")[:200]
        except Exception:  # noqa: BLE001
            pass
        log("warn", "embed HTTP 失败", status=exc.code, detail=detail)
        if cool:
            _block_until = time.time() + COOLDOWN_S
        return []
    except Exception as exc:  # noqa: BLE001
        if cool:
            log("warn", "embed 失败", error=f"{type(exc).__name__}: {exc}")
            _block_until = time.time() + COOLDOWN_S
        else:
            log("info", "embed 超时跳过", timeout=float(timeout or TIMEOUT))
        return []


def cosine(a, b) -> float:
    """和插件 `_cosine` 逐字相同的算式（不要换成 numpy：舍入差会让阈值判断飘）。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if not na or not nb:
        return 0.0
    return dot / (na * nb)
