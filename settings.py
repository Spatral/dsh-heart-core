"""v2 的个人/部署设置：一份 settings.json，面板可改，代码只读这一份。

为什么单独一个文件：用户 QQ / 会话 cid / 模型线路 / embedding 地址这些是"这台
部署是谁的"的值，原来散在 24 个文件的默认值里（`#730`）。现在统一从这儿读；
面板（`ops/panel`）直接写同一个文件，不用再和代码里各存一份。

环境变量仍然优先（部署/测试可以覆盖）：V2_OWNER、V2_OWNER_CID、V2_PROVIDER、
V2_REASONING、MEM_EMBED_URL、MEM_EMBED_MODEL、V2_PERSONA。改完 v2 要重启（模块导入时读）。

DEFAULTS 是公开的空白默认值，不写这台机器的账号和人格；生产值只放 settings.json。
"""
import json
import os

V2 = os.path.dirname(os.path.abspath(__file__))
PATH = os.getenv("V2_SETTINGS", os.path.join(V2, "settings.json"))

# 没有 settings.json 时退回这一份；生产账号/人格在 settings.json 里，不写进公开默认。
DEFAULTS = {
    "owner_qq": "",
    "owner_cid": "",
    "bot_aliases": ["阿岚"],
    "bot_aliases_soft": [],
    "nickname_ignore": [],
    "provider": "opencode",
    "reasoning": "low",
    "embed_url": "https://open.bigmodel.cn/api/paas/v4/embeddings",
    "embed_model": "embedding-3",
    "api_bases": {},   # {"opencode": "https://...", "deepseek": ""}；空 = 用代码里的默认地址
    "persona_path": "",   # 空 = personas/default.md；生产可在 settings.json 指定
}

_cache = {"key": None, "data": None}


def all() -> dict:
    """读整份设置（文件不在/坏就回默认；按 mtime+size 缓存）。"""
    try:
        st = os.stat(PATH)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if _cache["key"] == key and _cache["data"] is not None:
        return dict(_cache["data"])
    data = {}
    if key is not None:
        try:
            with open(PATH, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                data = raw
        except (OSError, ValueError):
            data = {}
    merged = dict(DEFAULTS)
    merged.update(data)
    _cache.update({"key": key, "data": merged})
    return dict(merged)


def text(key: str, default: str = "") -> str:
    v = all().get(key, default)
    if isinstance(v, str) and v.strip():
        return v.strip()
    return str(default)


def _env_or(key: str, env: str, default: str) -> str:
    v = os.getenv(env, "").strip()
    return v or text(key, default)


def owner_qq() -> str:
    return _env_or("owner_qq", "V2_OWNER", DEFAULTS["owner_qq"])


def owner_cid() -> str:
    return _env_or("owner_cid", "V2_OWNER_CID", f"{DEFAULTS['owner_cid']}")


def persona_path() -> str:
    """人格文件：环境变量 > settings.persona_path > 随包的通用预设。"""
    env = os.getenv("V2_PERSONA", "").strip()
    if env:
        return env
    configured = text("persona_path", "").strip()
    if configured:
        if os.path.isabs(configured):
            return configured
        return os.path.join(V2, configured)
    return os.path.join(V2, "personas", "default.md")


def provider() -> str:
    return _env_or("provider", "V2_PROVIDER", DEFAULTS["provider"]).lower()


def reasoning() -> str:
    return _env_or("reasoning", "V2_REASONING", DEFAULTS["reasoning"]).lower()


def embed_url() -> str:
    return _env_or("embed_url", "MEM_EMBED_URL", DEFAULTS["embed_url"])


def embed_model() -> str:
    return _env_or("embed_model", "MEM_EMBED_MODEL", DEFAULTS["embed_model"])


def api_base(provider: str = "") -> str:
    """聊天模型的 API 地址覆盖（空串 = 用 direct.py 里的默认）。"""
    p = (provider or "").strip().lower()
    bases = all().get("api_bases")
    if isinstance(bases, dict) and p:
        v = bases.get(p)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""
