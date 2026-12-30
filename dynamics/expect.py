"""账（未落地记忆）的状态写：开一笔、结一笔、取还挂着的那一笔。

读/浮现已经并入取记忆内核（`memory/surface.py`，同一个 `memories` 表）：
这里只留状态变化、过期的调用壳，不再有单独的取数门 / 提示块。
"""
import argparse
import json
import os
import random
import sqlite3
import sys
import time
import params  # noqa: E402  可调参数（v2/params.json，缺省=常量）

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)                      # $HEART_ROOT/v2
DB = os.getenv("MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))
CLIENT_DIR = os.getenv("MEM_CLIENT_DIR", os.path.join(V2, "memory"))
TYPE_ = "期待"

EXPIRED_H = 24.0

# 她嘴里那个"这会儿"：三档旧口径（12-12）。能精确到分钟时，felt 直接写
# 「YYYY-MM-DD HH:MM」（本地时间）；when_ts 只把它换算成时间戳，不自动关账。
# 时间戳只进处境给她当坐标（"他说这会儿，过了一个钟头了"），**不自动判失约**。
#
# 12-13 删掉「下次开口」：它不是时候，是"他任何一次说话"。套上去之后，他下班回来说
# 一句"今天没去家教"，程序就判"点到了、他失约"——可那句跟账毫无关系，而她等的那件事
# （他别再用那个词）其实是被满足的。没有准时候的账不填 when，只靠 related 进处境。
WHEN_ALIAS = {
    "这会儿": "now", "现在": "now", "now": "now", "马上": "now",
    "今晚": "tonight", "今晚上": "tonight", "今晚睡前": "tonight", "tonight": "tonight",
    "明早": "tomorrow", "明天": "tomorrow", "明天一早": "tomorrow", "tomorrow": "tomorrow",
}
WHEN_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")


def when_ts(when: str, now: float | None = None) -> int:
    """「我猜他这会儿会」/「五点半」→ 时间戳。给不出/认不出就 0。

    先认旧三档（这会儿→两小时后 / 今晚→23:00 / 明早→次日09:00），再认 felt 给的
    本地精确时间 `YYYY-MM-DD HH:MM[:SS]`（也收 T 分隔的 ISO 写法）。只做换算，
    不自动判失约、不在到期时关账。
    """
    raw = str(when or "").strip()
    w = WHEN_ALIAS.get(raw.lower(), "")
    now = time.time() if now is None else float(now)
    if w == "now":
        return int(now + 2 * 3600)
    if w == "tonight":
        lt = time.localtime(now)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 23, 0, 0, 0, 0, -1))
        if t <= now:
            t += 86400
        return int(t)
    if w == "tomorrow":
        lt = time.localtime(now)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, 9, 0, 0, 0, 0, -1))
        return int(t)
    raw = raw.replace("T", " ")
    for fmt in WHEN_FORMATS:
        try:
            return int(time.mktime(time.strptime(raw, fmt)))
        except (ValueError, OverflowError):
            continue
    return 0


def _via_client(who: str, limit: int):
    """优先走 memory2 的接口。接口还没上就返回 None（不是空列表，避免把"没实现"当"没账"）。

    实况（11-27 04:5x）：`expect_list(user_qq=... required, limit)`——不给 user_qq 直接报错
    （那边特意留成硬错，防"取全库"悄悄错过去）。
    """
    if not str(who or "").strip():
        return None
    if CLIENT_DIR not in sys.path:
        sys.path.insert(0, CLIENT_DIR)
    try:
        from client import MemorydClient  # noqa: E402

        r = MemorydClient().call("expect_list", user_qq=str(who), limit=int(limit))
        return list(r.get("items") or [])
    except Exception:  # noqa: BLE001  接口不存在 / 服务不在 / 参数不被认
        return None


def _via_db(who: str, limit: int):
    """退路：只读直查（记忆服务没起 / 接口变了）。

    排序口径要和记忆侧一致：**鲜度降序 + 只浮现 `freshness >= 0.90`**，不再看
    `due_at`（那一列 11-30 已删——它原来只为"过期按落空结"存在）。
    """
    # 记忆侧那张表同一份公式；它在 memory/ 目录下，和这份文件不在一个 sys.path 里
    if CLIENT_DIR not in sys.path:
        sys.path.insert(0, CLIENT_DIR)
    import strength  # noqa: E402

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(memories)")}
        where = ["type IN ('期望','期待','任务')", "active=1"]
        params = []
        if "awaiting" in cols:
            where.append("COALESCE(awaiting,0)=1")
        if str(who):
            where.append("(user_qq=? OR user_qq IS NULL OR user_qq='')")
            params.append(str(who))
        want = "id, judgment, created_at"
        want += ", predict" if "predict" in cols else ", '' AS predict"
        want += ", COALESCE(S,0) AS S, COALESCE(S_at,0) AS S_at"
        want += ", COALESCE(expect_at,0) AS expect_at" if "expect_at" in cols else ", 0 AS expect_at"
        want += ", COALESCE(impact,0) AS impact" if "impact" in cols else ", 0 AS impact"
        sql = f"SELECT {want} FROM memories WHERE " + " AND ".join(where)
        rows = list(con.execute(sql, params))
    finally:
        con.close()

    now = time.time()
    scored = []
    for r in rows:
        fresh = strength.freshness(float(r["S"] or 0), int(r["S_at"] or 0), now)
        if fresh < strength.STAGE_DR[0]:
            continue          # 已经沉下去的：不再算"在等"，但也不删
        scored.append((fresh, r))
    scored.sort(key=lambda x: (-x[0], int(x[1]["created_at"] or 0)))
    return [
        {
            "id": r["id"],
            # text = 期望（她在等什么）；expected = 预测（她以为他会怎么应）。两栏分开（#381）
            "text": (r["judgment"] or "").strip(),
            "expected": (r["predict"] or "").strip(),
            "created_at": r["created_at"] or 0,
            "freshness": round(fresh, 2),
            # when_ts（12-12）：她以为他这会儿会。0 = 没给（只判相关，不判失约）
            "expect_at": int(r["expect_at"] or 0),
            "impact": int(r["impact"] or 0),
        }
        for fresh, r in scored[:max(1, int(limit))]
    ]


def open_items(who: str, limit: int = 1) -> list[dict]:
    """库里还挂着的账，**不过注入门**。

    为什么单开一个：`fetch` 过了门，冷却/掷骰没中时返回空——调用方拿它判断
    "有没有一笔"，就会在旧账还挂着的时候再开一笔（12-07 00:53 就是这么来的：
    "等他真的去躺下" 挂上 2 分钟后，又开出 "他人在床上，别又坐起来"）。
    """
    try:
        items = _via_client(who, limit)
        if items is None:
            items = _via_db(who, limit)
    except Exception:  # noqa: BLE001  读不到就当没有：这里出错不许挡开账/挡一轮
        return []
    return [it for it in (items or []) if str(it.get("text") or "").strip()]


def has_open(who: str) -> bool:
    """有没有还没结算的账（不过门）。开新账之前必须问这一句。"""
    return bool(open_items(who, 1))


def expire(who: str, now: float | None = None, client=None) -> list[str]:
    """挂过 EXPIRED_H 还没结算的账：按"我不等了"关掉。

    这不是删：结局是 `given_up`，记忆侧会留一条经历（`#324`）。
    不做这一步，攒着的账会一直躺在库里，`awaiting=1` 永远为真。
    """
    ttl = float(params.num("expect.expire_h", EXPIRED_H)) * 3600.0
    now = time.time() if now is None else float(now)
    done: list[str] = []
    for it in open_items(who, 20):
        at = float(it.get("created_at") or 0)
        if not at or now - at <= ttl:
            continue
        mid = str(it.get("id") or "").strip()
        if not mid:
            continue
        try:
            r = close(mid, "given_up", actual="", feeling="", qq=str(who), client=client)
        except Exception:  # noqa: BLE001  记忆侧不在：下一轮再试
            continue
        if not r.get("error"):
            done.append(mid)
    return done


# ---------------- 写（只调 op，不碰库）----------------

def _client(timeout: float = 10.0):
    if CLIENT_DIR not in sys.path:
        sys.path.insert(0, CLIENT_DIR)
    from client import MemorydClient  # noqa: E402
    return MemorydClient(timeout=timeout)


def open_(who: str, want: str, predict: str, cid: str = "", scope: str = "private",
          client=None, anchor: str = "", his: str = "",
          when: str = "", impact: int = 0) -> dict:
    """挂一笔账。返回 {"id":…, "existing":bool}；连不上/没开写 → {"id":"", "error":…}。

    `anchor` 进处境（八到十二字那一点），`want` 只进库给结算；`his` 是开账时他那句
    原话，结算时判断"他做没做到"要有上下文（`#475`）。
    `when`（12-12）：「我猜他这会儿会」，四档见 `WHEN_ALIAS`；`impact` 是这件事多重，
    开账这一刻定的——结算时再给的那个已经被结果污染了。
    """
    try:
        return (client or _client()).call(
            "expect_open", user_qq=str(who), want=str(want),
            predict=str(predict), cid=str(cid), scope=str(scope),
            anchor=str(anchor), his=str(his),
            when_ts=when_ts(when), impact=int(impact or 0))
    except Exception as exc:  # noqa: BLE001
        return {"id": "", "error": f"{type(exc).__name__}: {exc}"}


def close(mem_id: str, outcome: str, surprise: str = "", actual: str = "",
          feeling: str = "", cid: str = "", qq: str = "", impact: int = 0,
          client=None) -> dict:
    """关一笔账：带结局和意外度，记忆侧会顺手写一条 episode。"""
    try:
        return (client or _client()).call(
            "expect_close", id=str(mem_id), outcome=str(outcome),
                              surprise=str(surprise or ""), actual=str(actual or ""),
                              feeling=str(feeling or ""), cid=str(cid or ""),
                              qq=str(qq or ""), impact=int(impact or 0))
    except Exception as exc:  # noqa: BLE001
        return {"closed": False, "error": f"{type(exc).__name__}: {exc}"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--who", required=True, help="这一轮说话的人的 QQ")
    ap.add_argument("--limit", type=int, default=3)
    args = ap.parse_args()

    items = open_items(args.who, args.limit)
    if not items:
        print("（0 条 → 这轮没有还挂着的未落地记忆）")
        return
    for it in items:
        print(it)


if __name__ == "__main__":
    main()
