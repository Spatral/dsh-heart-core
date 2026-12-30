"""注入串的计算搬进 memoryd（解钩子第 3 步）——一块一块搬。

为什么搬进这里，而不是新开一个进程（用户 11-21 的追问）：
注入本身是"读她的记忆、拼一段字"，这是记忆服务的活，不是门的活。
memoryd 已经在跑、systemd 管着、是她的记忆唯一写者、库就在它手边。
再起一个"会拼字的进程"等于把门的一部分装进新壳——那是搬家，不是脱离。

搬的规矩（和 B2 同一条）：
- **一块一个函数**，进 `BLOCKS`；搬完一块才搬下一块；
- 算出来的那一段必须和门那段**逐字相同**（比对脚本 `ops/tests/inject-ab.py`）；
- 只读：这里绝不写她的库、不写 state、不调 gate_put（写路径还在门上）；
- 语义/开关（top_k、预算、几小时）门那边怎么算，这里就怎么算——**不另立一套**。

已经搬的：`entity`（人物/群摘要 + 概念命中）。

旧注入块已从处境退场：`episode` / `profile` / `recall` 不再走
`person.encounter` 的注入门；老块和 `self_recent` 的旧路径只留在旧网关存档里。
"""
import json
import os
import re
import sqlite3
import time

import config
import embed
import hybrid
from log import log
from store import Store

# 门那边 v2_state.json 的位置：就在她库旁边（同一个 state 目录）
_STATE_DIR = os.path.dirname(config.DB_PATH)
_GATE = Store()  # 去重状态和 lastinj 都写在 gate_state（单一写者）
V2_STATE = os.getenv("MEM_V2_STATE", os.path.join(_STATE_DIR, "v2_state.json"))
# 插件那份 config.json：开关和阈值都以它为准（不另立一套默认值）
PLUGIN_CFG = os.getenv("MEM_PLUGIN_CFG", os.path.join(_STATE_DIR, "..", "config.json"))


class InjectError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _load_state() -> dict:
    try:
        with open(V2_STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001
        return {}


def _connect_ro():
    """只读连接：注入这块只查不改，不能给"顺手写一下"留口子。"""
    con = sqlite3.connect(
        f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=config.BUSY_TIMEOUT_MS / 1000
    )
    con.execute(f"PRAGMA busy_timeout={config.BUSY_TIMEOUT_MS}")
    return con


def _v2_cfg() -> dict:
    try:
        with open(PLUGIN_CFG, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("memory_v2") or {}
    except Exception:  # noqa: BLE001
        return {}


def user_key(cid: str) -> str:
    """会话 ID → 用户维度（跨群共享印象）。逐字照抄插件 `_user_key`。"""
    raw = str(cid or "")
    if not raw:
        return raw
    tail = raw.rsplit(":", 1)[-1]
    if "_" in tail:
        head = tail.split("_", 1)[0]
        if head.isdigit():
            return head
    return tail if tail.isdigit() else raw


def block_entity(cid: str, text: str = "", who: str = "") -> str:
    """注入"这个人是谁 / 在干嘛"，替代原来的 5 条画像。

    逐字照抄插件 `_entity_block`（main.py:2684）：同样的预算、同样的
    「用户 <号>」标签、200/120 字截断、概念只在消息里出现时才带。
    群聊里 `who` 是当前说话人；不传 who 才退回 user_key(cid)（私聊 cid 末段）。
    """
    cfg = _v2_cfg()
    if not (bool(cfg.get("enabled", True)) and bool(cfg.get("graph_enabled", True))):
        return ""
    budget = int(cfg.get("entity_inject_chars", 300))
    speaker = str(who or "").strip() or user_key(cid)
    gid = hybrid.group_id_of(cid)
    parts: list[str] = []
    used = 0
    con = _connect_ro()
    try:
        for kind, key in (("person", speaker), ("group", gid)):
            if not key:
                continue
            summary = hybrid.entity_summary(con, kind, key)
            if not summary:
                continue
            if gid and kind == "person" and key == hybrid.OWNER_QQ:
                summary = re.sub(r"(?<!其)他(?!们|人|乡|日)", "用户", summary)
            if kind == "group":
                label = f"群 {key}"
            elif key == hybrid.OWNER_QQ:
                label = f"用户 {key}"
            elif gid:
                label = f"群友 {key}"
            else:
                label = key
            line = f"{label}：{summary[:200]}"
            if used + len(line) > budget:
                continue
            parts.append(line)
            used += len(line)
        # 概念：名字直接出现在这条消息里才带，避免每轮都塞
        norm_msg = hybrid.norm_concept(text or "")
        if norm_msg and used < budget:
            for name, summary in hybrid.concept_entities(con, limit=40):
                norm = hybrid.norm_concept(name)
                if not summary or not norm or norm not in norm_msg:
                    continue
                line = f"{name}：{summary[:120]}"
                if used + len(line) > budget:
                    break
                parts.append(line)
                used += len(line)
    finally:
        con.close()
    if not parts:
        return ""
    return "【你了解的】\n" + "\n".join(parts)


# 名字 → 函数。加一块就在这里加一行；没在这张表里的块，接口会明说"还没搬"。
BLOCKS = {
    "entity": block_entity,
}


def render_meta(name: str, cid: str, text: str = "", hours: float | None = None,
                groups: list | None = None, who: str = "") -> tuple[str, dict]:
    """渲一块，并把"这块用了哪条记忆"一起交出去（给召回日志用）。"""
    block = str(name or "").strip()
    fn = BLOCKS.get(block)
    if fn is None:
        raise InjectError(
            "NOT_MOVED",
            f"block '{name}' 还没搬到 memoryd（已搬：{', '.join(BLOCKS)}）",
        )
    if not cid:
        raise InjectError("BAD_ARGS", "cid is required")
    started = time.time()
    extra: dict = {}
    if block == "entity":
        out = fn(cid, text, str(who or ""))
    else:
        out = fn(cid, text)
    out = out or ""
    # ms：这块里可能要发一次 embedding 请求（`recall`/`episode`），门那边按这个决定超时
    log("info", "inject", block=block, cid=cid, chars=len(out),
        ms=int((time.time() - started) * 1000))
    return out, extra


def render(name: str, cid: str, text: str = "", hours: float | None = None,
           groups: list | None = None, who: str = "") -> str:
    return render_meta(name, cid, text, hours=hours, groups=groups, who=who)[0]
