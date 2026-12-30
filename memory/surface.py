"""取记忆内核：把“浮现的/翻到的”条目按线索选出来。一个入口，两种用法。

- `surface`：不请自来。每轮模型调用前跑一次，给这一轮该想起的东西。
- `recall`：主动伸手。由 `turn._recall_fallback` 走记忆侧的 `recall` op；
  候选同样走这张表，未落地的账也是其中的一种。

账（`type=期望`）不是另一条通道：它就是 `memories` 里 `awaiting=1` 的一条。
这里只多做两件事：列候选时把未落地的账也算上；对未落地的条目按
“他的这句 / 她自己的话 / 到点 / 刚挂上 / 语义”和冷却、掷骰给权重。
真正的开、结不在这里（在 `expect_open` / `expect_close`）。
"""
import json
import os
import random
import re
import sqlite3
import time

import config
import embed
import hybrid
import strength
from bigrams import bigrams
from log import log

EXPECT_TYPES = ("期望", "期待")
FRESH_SHOW_S = 1800.0
SURFACE_COS = float(os.getenv("MEM_SURFACE_COS", "0.55"))
PARAMS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "params.json")
ROLL_EVERY = 3
COOLDOWN_H = (4.0, 12.0, 24.0)
LET_GO_ASKED = 3
SURFACE_LIMIT = 3
TIE_COS = float(os.getenv("MEM_SURFACE_TIE_COS", "0.03"))  # 语义近邻档：差在这以内才让近期先
REENTRY_GAP_S = float(os.getenv("MEM_REENTRY_GAP_S", str(4 * 3600)))  # 隔夜/长空档后算新一场
PLUGIN_CFG = os.getenv(
    "MEM_PLUGIN_CFG",
    os.path.join(os.path.dirname(config.DB_PATH), "..", "config.json"),
)


def _connect_ro():
    con = sqlite3.connect(
        f"file:{config.DB_PATH}?mode=ro", uri=True,
        timeout=getattr(config, "BUSY_TIMEOUT_MS", 5000) / 1000,
    )
    con.row_factory = sqlite3.Row
    return con


def _roll_p() -> float:
    """面板那个「账·掷中概率」；读 params.json（改完不用重启 memoryd）。"""
    try:
        with open(PARAMS_FILE, encoding="utf-8") as fh:
            v = float((json.load(fh) or {}).get("expect.roll_p", 0.15))
        return v if 0.0 <= v <= 1.0 else 0.15
    except Exception:  # noqa: BLE001
        return 0.15


def _cfg() -> dict:
    try:
        with open(PLUGIN_CFG, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("memory_v2") or {}
    except Exception:  # noqa: BLE001
        return {}


def _grams(text: str) -> set:
    return set(bigrams(str(text or ""), drop_stopwords=True).split())


def _state_get(store, mid: str) -> dict:
    try:
        return json.loads(store.gate_get(f"surf:{mid}") or "{}") or {}
    except Exception:  # noqa: BLE001
        return {}


def _state_put(store, mid: str, rec: dict) -> None:
    try:
        store.gate_put(f"surf:{mid}", json.dumps(rec, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _why_account(item: dict, *, his_text: str, her_text: str, query: str,
                 now: float, rec: dict, reentry: bool = False) -> tuple[str, bool, bool]:
    """未落地的账这一轮该不该浮。返回 (why, his_hit, self_hit)；空 why = 不浮。

    直接线索（他的话 / 刚挂上 / 到点一次）绕过冷却和掷骰；她自己的话不再
    直返（12-19：旧版 self_hit 绕过冷却/let_go，账会从她口里自己转回来）；
    到点不是每轮必弹：同一到点只在 shown_at 早于 expect_at 时触发一次（精确到
    分钟后，5 点答应 5 点半的账不会从 5:30 起每轮都插队）。其余按冷却、每三掷一
    和 let_go。
    """
    judgment = str(item.get("judgment") or "")
    predict = str(item.get("predict") or "")
    reasoning = str(item.get("reasoning") or "")
    acct_grams = _grams(f"{judgment} {predict} {reasoning}")
    his_hit = bool(acct_grams & _grams(his_text)) or bool(acct_grams & _grams(query))
    self_hit = bool(acct_grams & _grams(her_text))
    at = int(item.get("expect_at") or 0)
    created = int(item.get("created_at") or 0)
    shown = int(rec.get("shown") or 0)
    shown_at = float(rec.get("shown_at") or 0)
    if his_hit:
        return "his", his_hit, self_hit
    if at and now >= at and shown_at < at and not rec.get("let_go"):
        return "overdue", his_hit, self_hit
    if (str(his_text or "").strip() and not shown
            and created and now - created <= FRESH_SHOW_S):
        return "fresh", his_hit, self_hit
    # 没人提时的主动想起：let_go / 冷却先挡；语义是候选，不绕过它们，也不吃骰子
    if rec.get("let_go"):
        return "", his_hit, self_hit
    # 12-20：隔夜/长空档后重新进来，未落地的事先浮一次；同一空档不重复
    # （shown_at 在本场起点之后就不再算「刚进来」）。
    if reentry and now - shown_at >= REENTRY_GAP_S:
        return "reentry", his_hit, self_hit
    if shown:
        cool = COOLDOWN_H[min(max(shown - 1, 0), len(COOLDOWN_H) - 1)] * 3600.0
        if now - float(rec.get("shown_at") or 0) < cool:
            return "", his_hit, self_hit
    # 语义只做候选，且只在没有直接线索时才打这一次
    cue = f"{his_text or ''} {her_text or ''} {query or ''}".strip()
    if cue:
        try:
            vecs = embed.embed([cue, f"{judgment} {predict} {reasoning}"],
                               timeout=1.2, cool=False)
            if len(vecs) == 2 and embed.cosine(vecs[0], vecs[1]) >= SURFACE_COS:
                return "semantic", his_hit, self_hit
        except Exception:  # noqa: BLE001
            pass
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if rec.get("roll_day") == day:
        return "", his_hit, self_hit
    rec["turns"] = int(rec.get("turns") or 0) + 1
    if rec["turns"] % ROLL_EVERY:
        return "", his_hit, self_hit
    rec["roll_day"] = day
    if random.Random(f"{day}-{item.get('id')}").random() >= _roll_p():
        return "", his_hit, self_hit
    return "reminder", his_hit, self_hit


def _reentry_now(cid: str, now: float) -> bool:
    """这一轮是不是隔夜/长空档后的第一次进入。

    只用现成的 raw_msgs.at：最近一条离现在 ≥ 阈值，或最近两条之间有空档且
    现在还在空档后的第一段里。没有新参数、没有新状态。
    """
    cid = str(cid or "").strip()
    if not cid:
        return False
    try:
        con = _connect_ro()
        try:
            rows = con.execute(
                "SELECT DISTINCT at FROM raw_msgs WHERE cid=? AND at<=? "
                "ORDER BY at DESC LIMIT 2",
                (cid, int(now))).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return False
    if not rows:
        return False
    last = float(rows[0][0] or 0)
    prev = float(rows[1][0] or 0) if len(rows) > 1 else 0.0
    if now - last >= REENTRY_GAP_S:
        return True
    if prev and last - prev >= REENTRY_GAP_S:
        return True
    return False


def _account_items(store, *, cid: str, who: str, his_text: str, her_text: str, query: str,
                   now: float, write_state: bool = True) -> list:
    out = []
    reentry = _reentry_now(cid, now)
    for item in (store.awaiting_items(who) if hasattr(store, "awaiting_items") else []):
        mid = str(item.get("id") or "")
        if not mid:
            continue
        rec = _state_get(store, mid)
        old_shown = int(rec.get("shown") or 0)
        why, his_hit, self_hit = _why_account(
            item, his_text=his_text, her_text=her_text, query=query, now=now, rec=rec,
            reentry=reentry)
        if not why:
            if write_state:
                _state_put(store, mid, rec)  # 只是 rolling 计数
            continue
        if write_state:
            rec["shown"] = old_shown + 1
            rec["shown_at"] = now
            if self_hit:
                rec["asked"] = int(rec.get("asked") or 0) + 1
                if rec["asked"] >= LET_GO_ASKED:
                    rec["let_go"] = True
            _state_put(store, mid, rec)
        out.append({
            "id": mid,
            "kind": str(item.get("type") or "期望"),
            "state": "awaiting",
            "text": str(item.get("judgment") or ""),
            "when": int(item.get("created_at") or 0),
            "why": why,
            "reasoning": str(item.get("reasoning") or ""),
            # 第一次浮出来才带当时猜的那句；之后只带锚点（不计较他答没答）
            "predict": (str(item.get("predict") or "") if old_shown == 0 else ""),
            "expect_at": int(item.get("expect_at") or 0),
            "impact": int(item.get("impact") or 0),
            "scope": str(item.get("scope") or ""),
            "user_qq": str(item.get("user_qq") or ""),
        })
    return out


def _fresh_factor(s, s_at, now: float) -> float:
    """强度鲜度因子 0.8..1.2（和 `store._blend_strength` 同一公式）；没有 S 的算 1。"""
    try:
        sv, at = float(s or 0), int(s_at or 0)
    except (TypeError, ValueError):
        return 1.0
    if sv <= 0 or at <= 0:
        return 1.0
    w = float(os.getenv("MEMORYD_STRENGTH_MIX", "0.2"))
    if w <= 0:
        return 1.0
    return 1.0 + 2.0 * w * (strength.freshness(sv, at, now) - 0.5)


def _prefer_recent(hits: list, times: dict, factors: dict | None = None,
                   band: float | None = None) -> list:
    """语义相近的一档里，先看强度鲜度，再看近期。band 内的按
    (-strength 鲜度因子, created_at 降序)；档外不动（强度不把远处的旧事拉上来）。

    光按余弦取 top-K 会把今天真实发生的事挤掉；12-17 后再加上“被想起会记深”的
    `S` 鲜度（`_fresh_factor`），只有同一语义档里的重排，门槛不改。
    """
    if not hits:
        return hits
    band = TIE_COS if band is None else float(band)
    factors = factors or {}

    def factor(hit: dict) -> float:
        return float(factors.get(str(hit.get("id") or ""), 1.0) or 1.0)

    top = max(float(h.get("cos") or 0.0) for h in hits)
    if top <= 0:
        # 纯 BM25 / 没余弦：只按鲜度稳定重排，鲜度相同保持召回顺序
        return sorted(hits, key=factor, reverse=True)
    near, far = [], []
    for h in hits:
        (near if top - float(h.get("cos") or 0.0) <= band else far).append(h)
    near.sort(key=lambda h: (-factor(h),
                             -int(times.get(str(h.get("id") or ""), 0) or 0),
                             -float(h.get("cos") or 0.0)))
    return near + far


def _ordinary_items(*, cid: str, query: str, skip_ids: set, limit: int,
                    now: float | None = None, exclude_ids=None) -> list:
    if not query or limit <= 0:
        return []
    now = time.time() if now is None else float(now)
    cfg = _cfg()
    scope_sql, scope_params = hybrid.scope_filter(cid, None)
    try:
        con = _connect_ro()
    except Exception:  # noqa: BLE001
        return []
    try:
        hits = hybrid.recall_hybrid(con, query, max(limit * 4, 6), cfg,
                                    scope_sql, scope_params,
                                    exclude_ids=exclude_ids)
    except Exception:  # noqa: BLE001
        hits = []
    finally:
        con.close()
    if not hits:
        return []
    times = {}
    factors = {}
    awaiting = {}
    try:
        ids = [str(h.get("id") or "") for h in hits if h.get("id")]
        if ids:
            marks = ",".join("?" for _ in ids)
            con = _connect_ro()
            try:
                rows = con.execute(
                    f"SELECT id,created_at,COALESCE(S,0),COALESCE(S_at,0),"
                    f"COALESCE(awaiting,0) FROM memories WHERE id IN ({marks})",
                    ids).fetchall()
                for row in rows:
                    mid = str(row[0])
                    times[mid] = int(row[1] or 0)
                    factors[mid] = _fresh_factor(row[2], row[3], now)
                    awaiting[mid] = int(row[4] or 0)
            finally:
                con.close()
    except Exception:  # noqa: BLE001
        times, factors, awaiting = {}, {}, {}
    hits = _prefer_recent(hits, times, factors)
    min_score = float(cfg.get("min_score", 2.0))
    min_final = float(cfg.get("min_final_score", 0.4))
    out, used, seen_body = [], set(), set()
    for hit in hits:
        if "final" in hit and float(hit.get("final") or 0) < min_final:
            continue
        if "final" not in hit and float(hit.get("score") or 0) < min_score:
            continue
        mid = str(hit.get("id") or "")
        kind = str(hit.get("type") or "")
        # 12-20：未落地的任务也归账通道管；普通检索不能漏出它（否则绕开冷却/标成 history）。
        # 只管账的三种；别的 type 若带 awaiting=1，不该在这里被悄悄藏掉。
        if (not mid or mid in skip_ids or mid in used or kind in EXPECT_TYPES
                or (awaiting.get(mid) and kind == "任务")):
            continue
        body = str(hit.get("judgment") or "").strip()
        if not body or body[:24] in seen_body:
            continue
        seen_body.add(body[:24])
        used.add(mid)
        out.append({
            "id": mid,
            "kind": kind or "记忆",
            "state": "history",
            "text": body[:200],
            "when": int(times.get(mid, hit.get("created_at") or 0) or 0),
            "why": "semantic" if float(hit.get("cos") or 0) >= 0.5 else "memory",
            "scope": str(hit.get("scope") or ""),
            "user_qq": str(hit.get("user_qq") or ""),
        })
        if len(out) >= limit:
            break
    return out


def select(store, *, cid: str, who: str, his_text: str = "", her_text: str = "",
           query: str = "", limit: int = SURFACE_LIMIT, skip_ids=None,
           now: float | None = None, write_state: bool = True) -> dict:
    """取记忆：未落地的账 + 普通记忆，一轮只出一次。

    `skip_ids` 是最近已经给过的 id（v2 的 recall_recent）；只挡普通记忆，
    账的浮现由它自己的注意力权重管。
    """
    now = time.time() if now is None else float(now)
    skip = {str(x) for x in (skip_ids or [])}
    accounts = _account_items(
        store, cid=str(cid), who=str(who), his_text=str(his_text or ""),
        her_text=str(her_text or ""), query=str(query or ""), now=now,
        write_state=write_state)
    chosen_ids = {a["id"] for a in accounts}
    query_text = str(query or his_text or "").strip()
    if accounts:
        # 账浮出来时，普通记忆跟着它的上下文找（12-20）：昨晚那段「他中午起」就是
        # 从账的 reasoning 里带出来的，不再只拿她新说的第一句去撞。
        acct_ctx = " ".join(
            f"{a.get('text') or ''} {a.get('reasoning') or ''}" for a in accounts).strip()
        if acct_ctx:
            query_text = (query_text + " " + acct_ctx).strip()
    q = re.sub(r"^[^：\n]{1,24}：", "", query_text)
    q = q.split("【消息】")[-1].strip()
    ordinary = _ordinary_items(
        cid=str(cid), query=q,
        skip_ids=skip | chosen_ids, limit=max(0, int(limit) - len(accounts)),
        now=now, exclude_ids=chosen_ids)
    items = (accounts + ordinary)[:max(1, int(limit))]
    return {"items": items, "count": len(items)}


# 兼容式导出给调用方做“只读选一条”的小工具用
__all__ = ["select", "EXPECT_TYPES"]
