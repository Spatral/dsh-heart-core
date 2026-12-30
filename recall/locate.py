"""回忆第一步：先落场（L2），再翻句子（L3）。

现在的检索是"拿他这句话去撞片段"：一句话对全库算相似度，时间只当过滤条件。
人不是这样——她先想起来"大概是哪一阵"，落到"那天那场"，然后才看要不要往下翻原话。
`#485` 那次（11-26 的 0.560 压过昨晚的 0.550）就是缺了这一跳的直接后果。

这个文件只做一件事：**给一个时间窗，找出落在窗里的"场"**。

    window_episodes(since, until, cid) → [episode…]
    scene_row(ep)                      → 一条可以摆进【刚想起来的】的"这场"
    span(ep)                           → (start, end)，用来把片段检索压在场内

三条约定：
  · 只读（`mode=ro`）。检索不写库，写回走 memoryd（设计 §7 第 2 条）。
  · 一场要够得着才有用：`turns >= 2`、摘要非空（跟 `situation/episode.py` 同一个口径）。
  · 圈不到场就返回空——**空是合法结果**，不许拿"最近一场"顶上去（那就又变成猜了）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.getenv("MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))
_MEM = os.path.join(V2, "memory")
if _MEM not in sys.path:
    sys.path.append(_MEM)
import strength  # noqa: E402
import bigrams  # noqa: E402

MIN_TURNS = 2
MIN_CHARS = 10
SUMMARY_CHARS = 60       # 摆进处境时摘要截到多少


def _ro(db: str | None = None) -> sqlite3.Connection:
    db = db or DB
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def _when(start: float, end: float) -> str:
    """时间说成人话：今天 23:15–23:41 / 昨天 21:03–22:10 / 3 天前 09:12–09:40。"""
    now = time.time()
    s, e = time.localtime(start), time.localtime(end)
    day0 = time.mktime((time.localtime(now).tm_year, time.localtime(now).tm_mon,
                        time.localtime(now).tm_mday, 0, 0, 0, 0, 0, -1))
    day1 = time.mktime((s.tm_year, s.tm_mon, s.tm_mday, 0, 0, 0, 0, 0, -1))
    days = int(round((day0 - day1) / 86400))
    head = "今天" if days <= 0 else ("昨天" if days == 1 else ("前天" if days == 2 else f"{days} 天前"))
    tail = time.strftime("%H:%M", e) if (e.tm_year, e.tm_yday) == (s.tm_year, s.tm_yday) \
        else time.strftime("%m-%d %H:%M", e)
    return f"{head} {time.strftime('%H:%M', s)}–{tail}"


def _cols(con) -> set:
    return {r[1] for r in con.execute("PRAGMA table_info(episodes)")}


def _fetch(since, until, cid: str = "", limit: int = 600,
           db: str | None = None, now: float | None = None) -> list[dict]:
    """读 episodes 行；老库/测试库缺的列补 0 或空串，不抛错。"""
    try:
        con = _ro(db)
    except sqlite3.Error:
        return []
    try:
        cols = _cols(con)
        extra = []
        for name, default in (("feeling", "''"), ("mood_tag", "''"), ("impact", "0"),
                              ("S", "0"), ("S_at", "0"), ("created_at", "0")):
            extra.append(name if name in cols else f"{default} AS {name}")
        sql = ("SELECT id, cid, start_at, end_at, turns, summary, "
               + ", ".join(extra) + " FROM episodes WHERE COALESCE(turns,0) >= ? "
               "AND LENGTH(COALESCE(summary,'')) >= ?")
        params: list = [MIN_TURNS, MIN_CHARS]
        if since:
            sql += " AND end_at >= ? AND start_at < ?"
            params += [int(since), int(until or (since + 86400))]
        if cid:
            sql += " AND cid = ?"
            params.append(cid)
        sql += " ORDER BY start_at DESC LIMIT ?"
        params.append(int(limit))
        return [dict(r) for r in con.execute(sql, params)]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def window_episodes(since, until, cid: str = "", limit: int = 3,
                    db: str | None = None) -> list[dict]:
    """落在 [since, until) 里的场，按开始时间倒序。

    一场跨过窗口边界也算（`end_at >= since AND start_at < until`）——
    她说"昨晚"，那场从 23:50 聊到 00:10，不能因为跨了零点就整场丢掉。
    """
    if not since:
        return []
    until = until or (since + 86400)
    # 场级 episode 一场一条，读时不再合并；_fetch 已按 start_at 倒序。
    return _fetch(since, until, cid=cid, limit=limit, db=db)


def recent_scenes(cid: str = "", limit: int = 200, db: str | None = None) -> list[dict]:
    """没有时间词时的候选场：这个 cid 里最近能捞到的场（按时间倒序）。"""
    return _fetch(None, None, cid=cid, limit=limit, db=db)


_NOISE = ("用户", "阿岚")


def _qgrams(text: str) -> set:
    """查询的实词二元组；时间词也在内，没匹配的场自然掉分。

    "用户/阿岚" 是称呼不是内容——几乎每场都有，拿来算相关等于人人相关（12-15 实测）。
    """
    gs = set(bigrams.bigrams(text or "", drop_stopwords=True).split())
    for w in _NOISE:
        gs -= set(bigrams.bigrams(w, drop_stopwords=False).split())
    return gs


def _scene_text(ep: dict) -> str:
    parts = []
    for m in ep.get("members") or [ep]:
        parts.append(str(m.get("summary") or ""))
        parts.append(str(m.get("feeling") or ""))
        parts.append(str(m.get("mood_tag") or ""))
    return " ".join(parts)


def _relevance(qg: set, ep: dict) -> float:
    if not qg:
        return 0.0
    sg = set(bigrams.bigrams(_scene_text(ep), drop_stopwords=False).split())
    if not sg:
        return 0.0
    return len(qg & sg) / len(qg)


def _activity(ep: dict, now: float) -> float:
    """这场现在多容易被想起：成员里鲜度最高的一条。

    `S<=0`（老数据还没扫、测试库没这两列）→ 按 `impact` 补初值；
    鲜度公式在 `memory/strength.py`（FSRS：印象深→S 大→掉得慢）。
    """
    best = 0.0
    for m in ep.get("members") or [ep]:
        imp = int(m.get("impact") or 0)
        s = float(m.get("S") or 0)
        if s <= 0:
            s = strength.s0_of_impact(imp)
        s_at = int(m.get("S_at") or 0) or int(m.get("end_at") or m.get("start_at") or 0)
        best = max(best, strength.freshness(s, s_at, now))
    return best


def rank_scenes(query: str, cid: str, since=None, until=None, now: float | None = None,
                exclude=None, limit: int = 20, db: str | None = None) -> list[dict]:
    """选场：相关为主、活跃度为次（12-15，#605）。

    `since/until` 给了就在那一窗里选；没给就在这个 cid 的场里按相关找。
    返回按 (相关、活跃、开始时间) 降序的场，每场带 `_rel`/`_act` 供 flag 看。
    没匹配的场也返回（按活跃排）——"昨晚"这种只有时间词的查询还得能落场。
    """
    now = time.time() if now is None else float(now)
    if since:
        eps = window_episodes(since, until, cid=cid, limit=50, db=db)
    else:
        eps = recent_scenes(cid, limit=200, db=db)
    qg = _qgrams(query)
    drop = set(exclude or [])
    out = []
    for ep in eps:
        if str(ep.get("id") or "") in drop:
            continue
        rel = _relevance(qg, ep)
        act = _activity(ep, now)
        row = dict(ep)
        row["_rel"] = round(rel, 3)
        row["_act"] = round(act, 3)
        out.append(row)
    out.sort(key=lambda e: (-e["_rel"], -e["_act"], -int(e.get("start_at") or 0)))
    return out[:limit]


def pick_scene(query: str, cid: str, since=None, until=None, now: float | None = None,
               exclude=None, db: str | None = None) -> dict | None:
    rows = rank_scenes(query, cid, since=since, until=until, now=now,
                       exclude=exclude, limit=1, db=db)
    return rows[0] if rows else None


def span(ep: dict) -> tuple:
    return int(ep.get("start_at") or 0), int(ep.get("end_at") or 0)


def scene_row(ep: dict) -> dict:
    """一条"想起来的是这一场"。

    **不是**摘要记忆，是"熟"那一层：时间、几轮、一句概括。摆进处境时它跟
    摘要记忆长得不一样（`type="这场"`），因为她需要知道"这是一场，不是一句话"。
    """
    text = " ".join(str(ep.get("summary") or "").split())
    if len(text) > SUMMARY_CHARS:
        text = text[:SUMMARY_CHARS - 1] + "…"
    return {
        "id": "scene:" + str(ep.get("id") or ""),
        "type": "这场",
        "judgment": text,
        "created_at": int(ep.get("start_at") or 0),
        "when": _when(ep.get("start_at") or 0, ep.get("end_at") or 0),
        "turns": int(ep.get("turns") or 0),
        "scene_id": str(ep.get("id") or ""),
    }
