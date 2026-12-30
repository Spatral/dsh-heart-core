"""节点的强度和内容：联想要的两样东西，都在这儿取。

强度口径（`设计-记忆图-2026-11-25.md` §1）：
- `memory` / `episode`：`S`/`S_at` → `strength.freshness`（会掉，召回会推上去）
- `entity` 人：**好感**（情感系统写，这里只读 `people/{qq}.json`，不落库、不缓存）
- `entity` 事物/概念：`S`/`S_at`，和记忆同一条遗忘曲线
- `raw`：常量，叶子节点（走到它就不往下走了，不需要"多熟"）

一处不能混：好感 ≠ 记忆深刻度。好感只决定"朝这个人走的概率"；
"他做过什么让她记一辈子"在 episode/memory 的 S 和 impact 上。
"""
import json
import os

import config
import strength
from log import log

LEAF_STRENGTH = 0.5  # raw
PERSON_FLOOR = 0.05  # 好感到 0 也不能真为 0：等于"忘了这个人"，那不是遗忘，是删档
PEOPLE_DIR = os.getenv(
    "MEM_PEOPLE_DIR",
    # 12-01 搬进 v2：好感是关系量，写者是 v2/dynamics/bond.py（记忆只读，`设计-记忆图` §30）
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "people"),
)


def _affection(qq: str) -> float:
    """好感 0~100 → 0~1。只读不写：写者是情感系统（`ops.db #359`）。"""
    if not qq:
        return PERSON_FLOOR
    try:
        with open(os.path.join(PEOPLE_DIR, f"{qq}.json"), encoding="utf-8") as fh:
            value = float(json.load(fh).get("affection") or 0)
    except Exception:  # noqa: BLE001
        return PERSON_FLOOR
    return max(PERSON_FLOOR, min(1.0, value / 100.0))


def _entity(con, node_id: str):
    return con.execute(
        "SELECT kind,name,S,S_at FROM entities WHERE id=?", (str(node_id),)
    ).fetchone()


def strength_of(con, kind: str, node_id: str, now: int) -> float:
    kind = str(kind)
    if kind == "memory":
        row = con.execute(
            "SELECT COALESCE(S,0),COALESCE(S_at,0) FROM memories WHERE id=?", (node_id,)
        ).fetchone()
    elif kind == "episode":
        row = con.execute(
            "SELECT COALESCE(S,0),COALESCE(S_at,0) FROM episodes WHERE id=?", (node_id,)
        ).fetchone()
    elif kind == "entity":
        row = _entity(con, node_id)
        if row is None:
            return 0.0
        if row[0] == "person":
            return _affection(str(row[1] or ""))
        s_life = float(row[2] or 0) or float(strength.S0_MEMORY)
        return strength.freshness(s_life, int(row[3] or 0) or now, now)
    else:
        return LEAF_STRENGTH
    if row is None:
        return 0.0
    # 没回填过 S 的老行按"刚写的"算，不能按 0 算——0 会被当成"不存在"
    s_life = float(row[0] or 0) or float(strength.S0_MEMORY)
    return strength.freshness(s_life, int(row[1] or 0) or now, now)


def label(con, kind: str, node_id: str) -> str:
    """一句话说得清"这是谁/哪段/哪句"，给联想路径用。"""
    kind = str(kind)
    try:
        if kind == "memory":
            row = con.execute("SELECT type,judgment FROM memories WHERE id=?", (node_id,)).fetchone()
            return f"{row[0]}：{(row[1] or '')[:40]}" if row else ""
        if kind == "episode":
            row = con.execute("SELECT feeling FROM episodes WHERE id=?", (node_id,)).fetchone()
            return (row[0] or "")[:40] if row else ""
        if kind == "raw":
            row = con.execute("SELECT role,text FROM raw_msgs WHERE id=?", (node_id,)).fetchone()
            return f"{row[0]}：{(row[1] or '')[:40]}" if row else ""
        if kind == "entity":
            row = _entity(con, node_id)
            return f"{row[0]}:{row[1]}" if row else ""
    except Exception as exc:  # noqa: BLE001
        log("warn", "nodes label 失败", kind=kind, error=type(exc).__name__)
    return ""


def reinforce(con, kind: str, node_id: str, now: int) -> None:
    """记住这次被走到：S 涨一点（走一次 = 想起一次，和召回同一条公式）。"""
    table = {"memory": "memories", "episode": "episodes", "entity": "entities"}.get(str(kind))
    if not table:
        return
    row = con.execute(
        f"SELECT COALESCE(S,0),COALESCE(S_at,0) FROM {table} WHERE id=?", (str(node_id),)
    ).fetchone()
    if row is None:
        return
    s, s_at = float(row[0] or 0), int(row[1] or 0)
    s_new, s_at_new = strength.recall(s or strength.S0_MEMORY, s_at or int(now), now)
    con.execute(f"UPDATE {table} SET S=?,S_at=? WHERE id=?", (s_new, s_at_new, str(node_id)))


def config_note() -> dict:
    """排查用：现在按哪儿读好感。"""
    return {"people_dir": PEOPLE_DIR, "exists": os.path.isdir(PEOPLE_DIR)}
