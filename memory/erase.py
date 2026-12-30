"""删一个节点：只回答"这个节点没了"，不解释为什么。

顺序：索引（只有 memory 有）→ 边（正反两侧）→ 行。**事务由调用方管**——
阶梯一次删几十条要在同一个事务里，不能一条一个事务。

从此全库只有这里删 memories / episodes / raw_msgs / entities / links。
"""
import links

TABLES = {"memory": "memories", "episode": "episodes", "raw": "raw_msgs", "entity": "entities"}


def erase(con, kind: str, node_id: str) -> int:
    kind = str(kind)
    node_id = str(node_id or "")
    table = TABLES.get(kind)
    if not table or not node_id:
        return 0
    if kind == "memory":
        row = con.execute("SELECT rowid FROM memories WHERE id=?", (node_id,)).fetchone()
        if row:
            con.execute("DELETE FROM memories_fts WHERE rowid=?", (row[0],))
    con.execute(
        "DELETE FROM links WHERE (src_kind=? AND src_id=?) OR (dst_kind=? AND dst_id=?)",
        (kind, node_id, kind, node_id),
    )
    cur = con.execute(f"DELETE FROM {table} WHERE id=?", (node_id,))
    return int(cur.rowcount)


def erase_many(con, kind: str, ids) -> int:
    return sum(erase(con, kind, node_id) for node_id in (ids or []))


def relink(con, kind: str, old: str, new: str) -> int:
    """把指向 old 的边改指 new（实体合并用）。正反各出一行，重复的靠主键吃掉。"""
    kind, old, new = str(kind), str(old or ""), str(new or "")
    if not old or not new or old == new:
        return 0
    moved = 0
    for src_side in ("src", "dst"):
        other_kind, other_id = (
            ("dst_kind", "dst_id") if src_side == "src" else ("src_kind", "src_id")
        )
        rows = con.execute(
            f"SELECT {other_kind},{other_id},at FROM links WHERE {src_side}_kind=? AND {src_side}_id=?",
            (kind, old),
        ).fetchall()
        for o_kind, o_id, at in rows:
            moved += links.add(con, kind, new, o_kind, o_id, at)
    con.execute(
        "DELETE FROM links WHERE (src_kind=? AND src_id=?) OR (dst_kind=? AND dst_id=?)",
        (kind, old, kind, old),
    )
    return moved
