"""记忆阶梯的每日扫：算 `t/S`，越过一道道线就压档。

它是 `strength.py`（纯计算）的执行端，**只由 memoryd 调用**（单一写者）。
`ops/tools/strength-shadow.py` 是离线旁路，只读不写。

扫一遍做三件事：

1. **补新行**：`S` 还是 0 的行按 `impact` 给初值（幂等）；
2. **算**：`t/S` 越过 `K[stage]` 就压一档，阶只增；
3. **动**（`apply=True` 时）：stage 1 摘索引、stage 3 退役、过 `K_del` 物理删。

**stage 2（压成一句）没有实现**：它要一次 LLM 摘要，现在没有接。
遇到该压到第 2 档的，只记日志、**不前进**——留在第 1 档（还找得到），等摘要接上再压。
宁可停一档，不要用截断冒充摘要。
"""
from __future__ import annotations

import time

import erase as ERASE
import links as LINKS
import strength as M

KEEP = 0  # 占位：将来如果要"压到第几档就不再动"的白名单，加这里


def _cols(con, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def ensure_columns(con) -> list[str]:
    done = []
    for table in ("episodes", "memories"):
        cols = _cols(con, table)
        for col, decl in (("S", "REAL DEFAULT 0"), ("S_at", "INTEGER DEFAULT 0"),
                          ("stage", "INTEGER DEFAULT 0")):
            if col not in cols:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                done.append(f"{table}.{col}")
    return done


def backfill(con, now: float) -> dict:
    """S 为 0 的行按 impact 给初值。只补新的，不动已有的。"""
    out = {"episodes": 0, "memories": 0}
    for r in con.execute(
        "SELECT id,impact,end_at,created_at FROM episodes WHERE COALESCE(S,0)<=0"
    ).fetchall():
        at = int(r[2] or r[3] or now)
        con.execute("UPDATE episodes SET S=?, S_at=?, stage=COALESCE(stage,0) WHERE id=?",
                    (M.s0_of_impact(r[1]), at, r[0]))
        out["episodes"] += 1
    for r in con.execute(
        "SELECT id,created_at FROM memories WHERE COALESCE(S,0)<=0"
    ).fetchall():
        at = int(r[1] or now)
        con.execute("UPDATE memories SET S=?, S_at=?, stage=COALESCE(stage,0) WHERE id=?",
                    (float(M.S0_MEMORY), at, r[0]))
        out["memories"] += 1
    return out


def _act(con, table: str, item_id: str, stage: int, now: int) -> str:
    """压到第 stage 档。返回 'ok' / 'skip'（摘要没接）。"""
    if stage == 1:
        con.execute(f"UPDATE {table} SET embedding=NULL, stage=1 WHERE id=?", (item_id,))
        return "ok"
    if stage == 2:
        return "skip"          # 压成一句要 LLM，没接——留在第 1 档
    if stage == 3:
        if table == "episodes":
            # status 不在 ('done','merged') 里，注入三块都取不到
            con.execute("UPDATE episodes SET status='retired', stage=3 WHERE id=?", (item_id,))
        else:
            con.execute("UPDATE memories SET active=0, retired_at=?, stage=3 WHERE id=?",
                        (now, item_id))
        return "ok"
    return "ok"


def run(con, now: float | None = None, apply: bool = False) -> dict:
    now = time.time() if now is None else float(now)
    stats = {
        "apply": bool(apply),
        "now": int(now),
        "episodes": {"scanned": 0, "stage": 0, "skip": 0, "deleted": 0},
        "memories": {"scanned": 0, "stage": 0, "skip": 0, "deleted": 0},
    }
    for table in ("episodes", "memories"):
        rows = con.execute(
            f"SELECT id,S,S_at,stage FROM {table} WHERE COALESCE(S,0)>0"
        ).fetchall()
        for item_id, s, s_at, stage in rows:
            st = stats[table]
            st["scanned"] += 1
            stage = int(stage or 0)

            if M.is_deletable(s, s_at, stage, now):
                st["deleted"] += 1
                if apply:
                    # 删行和它的边一起走：全库只有 erase 一处删节点
                    ERASE.erase(con, "memory" if table == "memories" else "episode", item_id)
                continue

            want = M.due_stage(s, s_at, stage, now)
            if want <= stage:
                continue
            for step in range(stage + 1, want + 1):
                if apply:
                    res = _act(con, table, item_id, step, int(now))
                else:
                    res = "skip" if step == 2 else "ok"
                if res == "skip":
                    st["skip"] += 1
                    break
                st["stage"] += 1
    if apply:
        con.commit()
    if apply:
        stats["orphans"] = LINKS.prune_orphans(con)
    return stats
