"""混合召回（BM25 + 向量，RRF 融合）——从门里搬过来的那一半。

为什么要搬、为什么不能"差不多"：注入串里那条「相关记忆」就是它算出来的。
两边的口径差一点（候选数、中位数门槛、RRF 权重、排序），注入串就不同——
`ops/tests/inject-ab.py` 会当场抓到，所以这里逐字照抄插件
`StructuredMemoryStore.recall` / `recall_hybrid`（main.py:424 / 737）：

- FTS 的 SQL、字段、AND→OR 兜底；
- 向量全量扫 300 条、`vec_min_cos`、`vec_min_gap`（比中位数高多少才算"真的相关"）；
- RRF：`w_fts/(60+bm_rank) + w_vec/(60+vec_rank)`，×100 保留三位；
- 留下规则：向量够像 → 留；否则 BM25 命中且 `rel>=0.7` 且 `cos>=中位数` → 留。

不解释、不优化、不换算法。要改先改门那边，两边一起改。
"""
import json
import os
import re
import sys

_V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _V2 not in sys.path:
    sys.path.append(_V2)
import settings as v2settings  # noqa: E402

import embed
from bigrams import bigrams

OWNER_QQ = v2settings.owner_qq()


def scope_of(cid: str) -> str:
    """记忆来源：群聊 group:<群号> / 私聊 private:<QQ>。照抄插件 `_scope_of`。"""
    raw = cid or ""
    tail = raw.split(":")[-1]
    if "_" in tail:
        return "group:" + tail.split("_", 1)[1]
    if "GroupMessage" in raw:
        return "group:" + tail
    if tail:
        return "private:" + tail
    return ""


def scope_filter(cid: str, groups: list | None = None) -> tuple[str, list]:
    """谁能看到哪些记忆。照抄插件 `_scope_filter`，**唯一差别：没有 user_groups**。

    宿主这边问不到"这个 QQ 在哪些群"（那是门/AstrBot 的知识）。所以非用户的私聊
    少了一档 `group:<群号>`——对用户私聊（她的 DM）完全没影响，那条路径本来就不加过滤。
    这一档等门那边把成员表交出来再补，别在这儿瞎猜。
    """
    scope = scope_of(cid)
    tail = (cid or "").split(":")[-1]
    owner_private = f"private:{OWNER_QQ}"

    if scope.startswith("private:"):
        if tail == OWNER_QQ:
            return "", []
        # groups 由门传进来（宿主查不到"这个 QQ 在哪些群"，那知识在 AstrBot 那边）。
        # 传不到就退回"只看公共 + 自己的私聊"——宁可少看见几条，也不瞎猜。
        gids = [str(g) for g in (groups or []) if str(g).strip()]
        parts = ["m.scope='public'", "m.scope=?"]
        params = [f"private:{tail}"]
        if gids:
            marks = ",".join("?" for _ in gids)
            parts.append(f"m.scope IN ({marks})")
            params.extend(f"group:{g}" for g in gids)
        return "(" + " OR ".join(parts) + ")", params

    if not scope.startswith("group:"):
        return "", []
    speaker = tail.split("_")[0]
    if speaker == OWNER_QQ:
        return "(m.scope='public' OR m.scope=?)", [scope]
    return (
        "(m.scope='public' OR m.scope=? "
        "OR (m.scope LIKE 'private:%' AND m.scope<>?))",
        [scope, owner_private],
    )


def fts_recall(con, query: str, limit: int, scope_sql: str = "", scope_params=None) -> list[dict]:
    """BM25 召回。SQL 与兜底逻辑照抄插件 `recall`。"""
    grams = bigrams(query, drop_stopwords=True)
    if not grams:
        return []
    sql = (
        "SELECT m.id,m.user_qq,m.type,m.judgment,m.reasoning,m.tags,m.scope,"
        "bm25(memories_fts) AS score,m.S,m.S_at "
        "FROM memories_fts JOIN memories m ON m.rowid=memories_fts.rowid "
        "WHERE memories_fts MATCH ? AND m.active=1"
    )
    params: list = [grams]
    if scope_sql:
        sql += " AND " + scope_sql
        params.extend(scope_params or [])
    sql += " ORDER BY score LIMIT ?"
    params.append(int(limit))
    rows = con.execute(sql, params).fetchall()
    if not rows:
        # FTS5 的 MATCH 是 AND 语义：长句里个别词没命中就全查不到，退回 OR
        or_grams = " OR ".join(grams.split())
        params[0] = or_grams
        rows = con.execute(sql, params).fetchall()
    return [
        {
            "id": r[0], "user_qq": r[1], "type": r[2], "judgment": r[3],
            "reasoning": r[4], "tags": r[5], "scope": r[6] or "",
            "score": round(-r[7], 3) if r[7] is not None else 0.0,
            "S": r[8], "S_at": r[9],
        }
        for r in rows
    ]


def recall_hybrid(con, query: str, limit: int, cfg: dict,
                  scope_sql: str = "", scope_params=None,
                  exclude_ids=None) -> list[dict]:
    """BM25 + 向量，RRF 融合。向量不可用时退回纯 BM25（和门一样）。

    `exclude_ids`（12-20）：这一轮已经作为未落地项浮出的 id 不参与竞争——
    否则它自己（带着刚存进去的上下文）会顶成 top_cos、把相关的普通记忆全
    挤出 cutoff。
    """
    ex = {str(x) for x in (exclude_ids or []) if str(x).strip()}
    if not cfg.get("vector_enabled", True):
        hits = fts_recall(con, query, limit, scope_sql, scope_params)
        return [h for h in hits if str(h.get("id") or "") not in ex] if ex else hits
    w_vec = float(cfg.get("vector_weight", 0.7))
    w_fts = float(cfg.get("fts_weight", 0.3))

    vecs = embed.embed([query], timeout=1.2, cool=False)
    qvec = vecs[0] if vecs else None
    hits = fts_recall(con, query, 40, scope_sql, scope_params)
    if ex:
        hits = [h for h in hits if str(h.get("id") or "") not in ex]
    if not qvec:
        return hits[:limit]

    try:
        rows = con.execute(
            "SELECT id,user_qq,type,judgment,reasoning,tags,scope,embedding,S,S_at "
            "FROM memories WHERE active=1 AND embedding IS NOT NULL "
            "ORDER BY COALESCE(NULLIF(S_at,0),created_at) DESC LIMIT 300"
        ).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    scored = []
    for r in rows:
        if str(r[0]) in ex:
            continue
        try:
            vec = json.loads(r[7]) if r[7] else None
        except Exception:  # noqa: BLE001
            vec = None
        cos = embed.cosine(qvec, vec)
        if cos > 0:
            scored.append((cos, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    cosines = sorted(c for c, _ in scored)
    median = cosines[len(cosines) // 2] if cosines else 0.0
    top_cos = scored[0][0] if scored else 0.0
    floor = float(cfg.get("vec_min_cos", 0.45))
    gap = float(cfg.get("vec_min_gap", 0.08))
    vec_ok = bool(scored) and top_cos >= floor and (top_cos - median) >= gap
    cutoff = max(floor, top_cos - 0.06) if vec_ok else 2.0

    max_rel = max([(h.get("score") or 0) for h in hits] or [0]) or 1.0
    merged = {}
    for h in hits:
        merged[h["id"]] = {"row": h, "rel": float(h.get("score") or 0) / max_rel, "cos": 0.0}
    cos_all = {r[0]: cos for cos, r in scored}
    for item in merged.values():
        item["cos"] = cos_all.get(item["row"]["id"], 0.0)
    for cos, r in scored:
        if cos < cutoff:
            continue
        item = merged.get(r[0])
        if item:
            item["cos"] = cos
        else:
            merged[r[0]] = {
                "row": {
                    "id": r[0], "user_qq": r[1], "type": r[2],
                    "judgment": r[3], "reasoning": r[4], "tags": r[5],
                    "scope": r[6] or "",
                    "score": 0.0, "S": r[8], "S_at": r[9],
                },
                "rel": 0.0,
                "cos": cos,
            }
    if not merged:
        return []
    bm_rank = {h["id"]: i for i, h in enumerate(sorted(hits, key=lambda x: -(x.get("score") or 0)))}
    vec_rank = {r[0]: i for i, (cos, r) in enumerate(scored) if vec_ok and cos >= cutoff}
    out = []
    for mid, item in merged.items():
        rel, cos = item["rel"], item["cos"]
        rrf = 0.0
        if mid in bm_rank:
            rrf += w_fts / (60 + bm_rank[mid])
        if mid in vec_rank:
            rrf += w_vec / (60 + vec_rank[mid])
        h = dict(item["row"])
        h["cos"] = round(cos, 3)
        h["final"] = round(rrf * 100, 3)
        keep = False
        if vec_ok and cos >= cutoff:
            keep = True
        elif mid in bm_rank:
            keep = rel >= 0.7 and cos >= median
        if keep:
            out.append(h)
    out.sort(key=lambda x: x["final"], reverse=True)
    return out[:limit]


def recent_memories(con, user_qq: str, limit: int = 8) -> list[dict]:
    """取某人最近的记忆（画像命中时顺带带上的那几条）。照抄插件同名方法。"""
    rows = con.execute(
        "SELECT id,type,judgment,tags FROM memories "
        "WHERE user_qq=? AND active=1 ORDER BY created_at DESC LIMIT ?",
        (user_qq, int(limit)),
    ).fetchall()
    return [{"id": r[0], "type": r[1], "judgment": r[2], "tags": r[3]} for r in rows]


# ---- 概念名规范化（照抄插件 `_norm_concept`）----
_CONCEPT_SUFFIX = ("项目", "事情", "东西", "的事情", "的项目", "相关", "方面")
_CONCEPT_BAD_CHARS = re.compile(r"[\s·．.、，,。:：;\-—_'\"“”‘’()（）\[\]【】]+")


def norm_concept(name: str) -> str:
    text = (name or "").strip()
    if not text:
        return ""
    out = []
    for ch in text:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    text = "".join(out)
    text = _CONCEPT_BAD_CHARS.sub("", text)
    for suffix in _CONCEPT_SUFFIX:
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            text = text[: -len(suffix)]
    return text.lower()


def group_id_of(cid: str) -> str:
    """群号：`…:GroupMessage:<发送者>_<群号>` 或 `…:GroupMessage:<群号>` → 群号。"""
    raw = str(cid or "")
    if ":GroupMessage:" not in raw:
        return ""
    tail = raw.rsplit(":", 1)[-1]
    if "_" in tail:
        tail = tail.rsplit("_", 1)[-1]
    return tail if tail.isdigit() else ""


def entity_summary(con, kind: str, key: str) -> str:
    """取一个人/群实体的一句话摘要。主键就是 `ent:<kind>:<号码>`。"""
    if not key:
        return ""
    row = con.execute(
        "SELECT summary FROM entities WHERE id=?", (f"ent:{kind}:{key}",)
    ).fetchone()
    return (row[0] or "").strip() if row else ""


def concept_entities(con, limit: int = 40) -> list[tuple[str, str]]:
    rows = con.execute(
        "SELECT name,summary FROM entities WHERE kind='concept' "
        "ORDER BY COALESCE(S_at,updated_at) DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    return [(r[0] or "", (r[1] or "").strip()) for r in rows]


def snippet(text: str, query: str, limit: int = 100) -> str:
    """长记忆里挑最相关的一小段：身份句 + 信息量最大的句子。照抄插件 `_snippet`。"""
    raw = (text or "").strip()
    if len(raw) <= limit:
        return raw
    clauses = [c.strip() for c in re.split(r"[。！？；\n]", raw) if c.strip()]
    if not clauses:
        return raw[:limit]
    qchars = set(re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", query or ""))

    def score(c: str) -> int:
        return sum(1 for ch in set(c) if ch in qchars)

    picked = [clauses[0]] if clauses else []
    used = len(clauses[0]) if clauses else 0
    rest = sorted(clauses[1:], key=lambda c: (score(c), len(c)), reverse=True)
    for c in rest:
        if used + len(c) + 1 > limit:
            continue
        picked.append(c)
        used += len(c) + 1
        if used >= limit * 0.8:
            break
    order = {c: i for i, c in enumerate(clauses)}
    picked.sort(key=lambda c: order.get(c, 0))
    return "；".join(picked)[:limit]
