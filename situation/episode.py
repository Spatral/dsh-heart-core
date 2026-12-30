"""【上一场】——紧挨着的那一场聊了什么（场级 episode 摘要，只读）。

场级 episode 由 `situation/scene_flow.py` 在收场时写：source='场'，一场一条。
这里只读最近一条，渲染成【上一场】。旧的碎 episode 标 source='对话'，不再往
这里来。

什么时候给它看由调用方决定：新场开头、她还没在这个场里说出第一句话之前
（`turn/turn.py` 里 `has_bot` 判的），说出口后就不再带。

视角：摘要按第一人称写（「我」/「他」），原样贴，不改写。
"""
import os
import sqlite3
import time

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.getenv("MEM_DB", os.path.join(os.path.dirname(BASE), "memory", "state", "memories.db"))

MIN_CHARS = 10
LINE_CHARS = 180
SOURCE = "场"
MARK = "【上一场】"


def _connect_ro(db):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def _when(start: float, end: float, now: float | None = None) -> str:
    """时间说成人话。"""
    now = time.time() if now is None else now
    t = time.localtime(int(start))
    d0 = time.localtime(now)
    day0 = time.mktime((d0.tm_year, d0.tm_mon, d0.tm_mday, 0, 0, 0, 0, 0, -1))
    day1 = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    days = int(round((day0 - day1) / 86400))
    hm = time.strftime("%H:%M", t)
    if days <= 0:
        head = hm
    elif days == 1:
        head = f"昨天 {hm}"
    elif days == 2:
        head = "前天"
    elif days < 60:
        head = f"{days} 天前"
    else:
        head = "很久以前"
    e = time.localtime(int(end))
    same_day = (e.tm_year, e.tm_yday) == (t.tm_year, t.tm_yday)
    tail = time.strftime("%H:%M", e) if same_day else time.strftime("%m-%d %H:%M", e)
    return f"{head}–{tail}"


def _trim(text: str) -> str:
    """摘要在句号处截断；一整句都放不下才硬切，切了就带省略号。"""
    s = " ".join(str(text or "").split())
    if len(s) <= LINE_CHARS:
        return s
    cut = s[:LINE_CHARS]
    best = max(cut.rfind(p) for p in "。！？")
    if best >= LINE_CHARS // 3:
        return cut[:best + 1]
    return cut.rstrip("，、,;；") + "……"


def read(cid: str, now: float | None = None, limit: int = 1,
         db: str | None = None) -> list:
    """最近几场（source='场'）。取不到就是空列表——不编一场出来。"""
    try:
        con = _connect_ro(db or DB)
        try:
            rows = con.execute(
                "select start_at, end_at, turns, summary, feeling, mood_tag from episodes "
                "where cid = ? and source = ? and length(coalesce(summary,'')) >= ? "
                "order by end_at desc limit ?",
                (str(cid), SOURCE, MIN_CHARS, int(limit)),
            ).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001  读不到就当没有
        return []
    return [dict(r) for r in rows]


def block(cid: str, now: float | None = None, limit: int = 1,
          db: str | None = None, with_mood: bool = True) -> str:
    """最近一场的字；没有就不出这一块（不留空标题）。"""
    items = read(cid, now=now, limit=limit, db=db)
    if not items:
        return ""
    lines = [MARK]
    for it in items:
        when = _when(it["start_at"], it["end_at"], now)
        body = _trim(it["summary"])
        tag = str(it.get("mood_tag") or "").strip()
        if with_mood and tag:
            body = body.rstrip("。") + f"。（那阵子{tag}）"
        lines.append(f"  {when} —— {body}")
    return "\n".join(lines)


def main():
    import argparse
    import datetime
    ap = argparse.ArgumentParser()
    ap.add_argument("--cid", required=True)
    ap.add_argument("--db", default=None, help="换一个库看（影子/副本）")
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--no-mood", action="store_true")
    a = ap.parse_args()
    out = block(a.cid, limit=a.n, db=a.db, with_mood=not a.no_mood)
    print(out or "（没有场级 episode）")
    for it in read(a.cid, limit=a.n, db=a.db):
        print("   ·", datetime.datetime.fromtimestamp(it["end_at"]).strftime("%m-%d %H:%M"),
              "turns=", it["turns"], "chars=", len(it["summary"] or ""))


if __name__ == "__main__":
    main()
