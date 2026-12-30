"""被想起一次：把记忆/经历的强度按 FSRS 推一格。

只做一件事：给定 id 列表，在**一个事务**里找 memories / episodes，
`S` 按 `strength.recall` 更新，`S_at` 记到这一次。找不到、退役、已删的跳过。
不解释"她为什么想起"，也不决定哪些条目该算想起——那是调用方（合梦/回忆册）的事。
"""
from __future__ import annotations

import time

from log import log
import strength

MAX_IDS = 50


def run(con, ids, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else int(now)
    want: list[str] = []
    seen: set[str] = set()
    for raw in ids or []:
        mid = str(raw or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            want.append(mid)
        if len(want) >= MAX_IDS:
            break
    out = {"requested": len(want), "memories": 0, "episodes": 0}
    if not want:
        return out

    marks = ",".join("?" for _ in want)
    mem_rows = con.execute(
        f"SELECT id,COALESCE(S,0),COALESCE(S_at,0) FROM memories "
        f"WHERE active=1 AND id IN ({marks})",
        want,
    ).fetchall()
    ep_rows = con.execute(
        f"SELECT id,COALESCE(S,0),COALESCE(S_at,0) FROM episodes "
        f"WHERE status='done' AND id IN ({marks})",
        want,
    ).fetchall()

    for table, rows, key in (
        ("memories", mem_rows, "memories"),
        ("episodes", ep_rows, "episodes"),
    ):
        for row_id, s, s_at in rows:
            s_new, at_new = strength.recall(
                float(s or 0), int(s_at or 0) or now, now
            )
            con.execute(
                f"UPDATE {table} SET S=?,S_at=? WHERE id=?",
                (s_new, at_new, str(row_id)),
            )
            out[key] += 1

    log("info", "reinforce", requested=out["requested"],
        memories=out["memories"], episodes=out["episodes"])
    return out
