"""记忆图的边：一张表，只回答"谁和谁连着"。

不存权重（共现本身会强化节点，边权是节点强度的副本）、不存关系名（关系从内容里读）、
不分方向（正反各存一行，查只走 src 一侧，索引不废）。

`kind` 只有四种：`memory` / `episode` / `raw` / `entity`。
实体不再细分 person/group/concept —— 节点 id 自己编码了（`ent:person:…`），
要分就读 `entities.kind`。
"""
from log import log

KINDS = ("memory", "episode", "raw", "entity")

DDL = (
    "CREATE TABLE IF NOT EXISTS links("
    " src_kind TEXT NOT NULL, src_id TEXT NOT NULL,"
    " dst_kind TEXT NOT NULL, dst_id TEXT NOT NULL,"
    " at INTEGER NOT NULL,"
    " PRIMARY KEY(src_kind, src_id, dst_kind, dst_id))",
    "CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_kind, src_id)",
)


def ensure(con) -> None:
    for sql in DDL:
        con.execute(sql)


def add(con, a_kind: str, a_id: str, b_kind: str, b_id: str, at: int) -> int:
    """连一条边：正反各一行。同一对重复连不刷新时间（`at` 是首次连上的时刻）。"""
    a_kind, b_kind = str(a_kind), str(b_kind)
    a_id, b_id = str(a_id), str(b_id)
    if not a_id or not b_id or a_kind not in KINDS or b_kind not in KINDS:
        return 0
    if (a_kind, a_id) == (b_kind, b_id):
        return 0
    return add_many(con, [(a_kind, a_id, b_kind, b_id)], at)


def add_many(con, edges, at: int) -> int:
    """批量连边。`edges` 是 [(a_kind, a_id, b_kind, b_id), ...]，会展开成正反两行。"""
    rows = []
    ts = int(at)
    for a_kind, a_id, b_kind, b_id in edges or []:
        a_kind, b_kind = str(a_kind), str(b_kind)
        a_id, b_id = str(a_id or ""), str(b_id or "")
        if not a_id or not b_id:
            continue
        if a_kind not in KINDS or b_kind not in KINDS:
            continue
        if (a_kind, a_id) == (b_kind, b_id):
            continue
        rows.append((a_kind, a_id, b_kind, b_id, ts))
        rows.append((b_kind, b_id, a_kind, a_id, ts))
    if not rows:
        return 0
    con.executemany(
        "INSERT OR IGNORE INTO links(src_kind,src_id,dst_kind,dst_id,at) VALUES(?,?,?,?,?)",
        rows,
    )
    return len(rows)


def neighbors(con, kind: str, node_id: str, limit: int = 50) -> list[dict]:
    """一跳的邻居（不排序、不装载内容——强度排序由 `nodes` 那边做）。"""
    # 按 at 倒序：被上限截断时留下的是"最近的"，不是任意 40 条
    rows = con.execute(
        "SELECT dst_kind,dst_id,at FROM links WHERE src_kind=? AND src_id=? "
        "ORDER BY at DESC LIMIT ?",
        (str(kind), str(node_id), int(limit)),
    ).fetchall()
    return [{"kind": r[0], "id": r[1], "at": r[2]} for r in rows]


def count(con) -> int:
    return int(con.execute("SELECT COUNT(*) FROM links").fetchone()[0])


TABLES = {"memory": "memories", "episode": "episodes", "raw": "raw_msgs", "entity": "entities"}


def orphans(con) -> list[tuple]:
    """指向已不存在节点的边（正反各算一条）。

    有边就一定有"删了这头忘了那头"的可能；这是最后一道，不是主路径。
    """
    seen: dict = {}

    def alive(kind: str, node_id: str) -> bool:
        key = (kind, node_id)
        if key not in seen:
            table = TABLES.get(kind)
            try:
                seen[key] = bool(table) and con.execute(
                    f"SELECT 1 FROM {table} WHERE id=? LIMIT 1", (node_id,)
                ).fetchone() is not None
            except Exception:  # noqa: BLE001
                # 查不了（表不在）就别删：宁可留一条脏边，也不猜着删
                seen[key] = True
        return seen[key]

    stale = [
        (a_k, a_id, b_k, b_id)
        for a_k, a_id, b_k, b_id in con.execute(
            "SELECT src_kind,src_id,dst_kind,dst_id FROM links"
        )
        if not alive(a_k, a_id) or not alive(b_k, b_id)
    ]
    return stale


def prune_orphans(con) -> int:
    stale = orphans(con)
    for edge in stale:
        con.execute(
            "DELETE FROM links WHERE src_kind=? AND src_id=? AND dst_kind=? AND dst_id=?",
            edge,
        )
    if stale:
        log("info", "links_prune_orphans", removed=len(stale))
    return len(stale)
