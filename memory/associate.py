"""联想：从一个节点出发，走一两步。

三件事定死了它的形状：

1. **seed 由调用方给**（"想"的那一步给）：一个节点；或者给一句话，这里用语义顶 1 定。
   函数不猜她"现在在想什么"。
2. **跳 = 从一个条目跨到另一个条目**（memory / episode）。中间经过实体（人/群/概念）
   是白走、不记跳——否则"话题→记忆"一跳、"记忆→人"又一跳，就到不了另一条经历了。
3. **按节点强度采样，不取最大**，跳出来全是低权就返回空。
   取最大会让联想变成复读机：问同一件事永远想起同一件（`ops.db #352`）。
"""
import json
import random
import time

import embed
import hybrid
import inject
import links as LINKS
from log import log
import nodes

# 联想只吐"事"：一条判断、一段经历。原话不进结果——它没有向量、过不了话题门，
# 端出来的是他随口的一句话，不是"她想起的事"（要原话是 recall/来处查询的活）。
ITEM_KINDS = ("memory", "episode")
TEMP = 1.5          # 采样温度：越大越随机
HOP_DECAY = 0.6     # 每远一跳，分数打折
MIN_STRENGTH = 0.15  # 低于这个就不给——"想不起来"要能真的返回空
NEIGHBOR_CAP = 40    # 单次展开的上限，防大节点把队列撑爆
RELAY_ITEM_CAP = 200  # 中继（人/话题）名下最多捞多少条：用户名下有 1000+ 条边，40 条会漏掉大半
# 话题连续性：跳到的条目必须跟**当前话题**有语义关联，否则只靠"同一个人"会把话题带跑
# （从"记忆的形成"跳到"他嗓子哑要带水"，是走边走到的人，不是她想到的事）。
# 阈值是**相对**的，不是绝对门限：embedding-3 上两句不相干的中文也有 ~0.48（随机两条记忆
# 的均值 0.481、p90 0.590），拿 0.3 当闸门等于没闸。所以两道一起用：
#   cos ≥ max(TOPIC_MIN, 本次最高分 - TOPIC_WINDOW)
# 一道挡住"跟随机句子一样远"的，一道挡住"同一批里明显跑题的"。
TOPIC_MIN = 0.55     # 绝对底线：比 90% 的随机句对（p90=0.590）还近才算沾边
TOPIC_WINDOW = 0.08  # 相对窗口：只留接近本次最高分的（占位，等真实联想日志校准）
NO_VEC_PENALTY = 0.6  # 没有向量的节点（原话）不能过语义门，按结构连（属于那一段），打个折
# 跨类型余弦系统性偏低：同一件事，经历(叙述句)↔记忆(短语) 约 0.52，无关的 0.30~0.39。
# 所以"经历当锚、记忆当候选"时底线放宽一点，否则从经历出发几乎永远空。
CROSS_TYPE_SLACK = 0.05
SEED_MIN_COS = 0.55   # 用一句话找 seed 时，top1 跟它自己的余弦低于这个就不要——宁可不联想，也别硬凑
#                        （同一个数用在话题门上：随机两句中文本来就是 ~0.48）


def _visible(con, kind: str, node_id: str, cid: str) -> bool:
    """这一轮看得见吗：记忆/经历按 scope，原话按 cid，实体不管（人不是私密内容）。

    退役的不浮现（`stage>=3` / `active=0` / `episodes.status='retired'`）：
    "想不起来"主要靠**退役加删除**（阶梯那道），不是靠一个低权阈值——
    鲜度掉得很慢（`K_del=90` 那次都还有 0.5），拿它当"想不起来"的开关是假的。
    """
    if kind in ("memory", "episode"):
        table = "memories" if kind == "memory" else "episodes"
        row = con.execute(
            f"SELECT scope FROM {table} WHERE id=?", (node_id,)
        ).fetchone()
        if row is None:
            return False
        scope = str(row[0] or "")
        if scope and scope != hybrid.scope_of(cid):
            return False
        alive_sql = (
            "SELECT 1 FROM memories WHERE id=? AND active=1 AND COALESCE(stage,0)<3"
            if kind == "memory"
            else "SELECT 1 FROM episodes WHERE id=? AND status<>'retired' AND COALESCE(stage,0)<3"
        )
        return con.execute(alive_sql, (node_id,)).fetchone() is not None
    return True


def _vec(con, kind: str, node_id: str):
    """节点的向量（memory/episode/concept 有；原话和人没有）。"""
    if kind == "memory":
        row = con.execute("SELECT embedding FROM memories WHERE id=?", (node_id,)).fetchone()
    elif kind == "episode":
        row = con.execute("SELECT embedding FROM episodes WHERE id=?", (node_id,)).fetchone()
    elif kind == "entity":
        row = con.execute("SELECT embedding FROM entities WHERE id=?", (node_id,)).fetchone()
    else:
        return None
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except Exception:  # noqa: BLE001
        return None


def _topic(anchor, vec) -> float | None:
    if not anchor or not vec:
        return None
    return embed.cosine(anchor, vec)


def _sample(pool: list[dict], rng: random.Random, k: int) -> list[dict]:
    """按 `score` 加权、不放回地抽 k 个（候选里的 `score` 就是它的权重）。"""
    left = list(pool)
    picked = []
    while left and len(picked) < k:
        weights = [max(1e-6, float(it["score"])) ** (1.0 / TEMP) for it in left]
        total = sum(weights)
        point = rng.random() * total
        acc = 0.0
        for idx, weight in enumerate(weights):
            acc += weight
            if acc >= point:
                picked.append(left.pop(idx))
                break
        else:
            picked.append(left.pop())
    return picked


def _seed_from_query(con, query: str, cid: str):
    """一句话 → 语义 top1 当 seed。话题到 seed 这一段不算跳。

    这是**退路**：调用方能给确定的锚就别用这个。给了下限——top1 跟这句话的余弦
    低于 `SEED_MIN_COS` 就返回 None（宁可这次不想起，也别硬凑一件不相干的事）。
    """
    if not query.strip():
        return None
    scope_sql, scope_params = hybrid.scope_filter(cid)
    hits = hybrid.recall_hybrid(con, query, 1, inject._v2_cfg(), scope_sql, scope_params)
    if not hits:
        return None
    top = hits[0]
    cos = top.get("cos")
    if cos is not None and float(cos) < SEED_MIN_COS:
        return None
    return ("memory", str(top["id"]))


def _resolve_seed(con, seed_kind: str, seed_id: str):
    """调用方可以只给 `person/group/concept` + 号码/名字，这里翻成实体 id。"""
    kind, node_id = str(seed_kind), str(seed_id or "")
    if kind in ("memory", "episode") and node_id:
        # 允许给 id 前缀（人来手测时常只贴前 8 位）：唯一命中才算，不唯一就当没有
        table = {"memory": "memories", "episode": "episodes"}[kind]
        row = con.execute(f"SELECT id FROM {table} WHERE id=?", (node_id,)).fetchone()
        if row:
            return (kind, str(row[0]))
        rows = con.execute(f"SELECT id FROM {table} WHERE id LIKE ? LIMIT 2",
                           (node_id + "%",)).fetchall()
        return (kind, str(rows[0][0])) if len(rows) == 1 else None
    if kind in ("person", "group", "concept") and node_id:
        row = con.execute(
            "SELECT id FROM entities WHERE kind=? AND (name=? OR id=?) LIMIT 1",
            (kind, node_id, node_id),
        ).fetchone()
        if row:
            return ("entity", str(row[0]))
        return None
    return (kind, node_id) if kind and node_id else None


def _relay_kind(con, kind: str, node_id: str) -> str:
    """中继是什么：`person/group`（锚不动）、`concept`（锚跟着走）、`item`（条目直连）。"""
    if kind != "entity":
        return "item"
    row = con.execute("SELECT kind FROM entities WHERE id=?", (node_id,)).fetchone()
    return (row[0] if row else "") or "entity"


def _vec_or_none(con, kind, node_id):
    try:
        return _vec(con, kind, node_id)
    except Exception:  # noqa: BLE001
        return None


def run(con, seed_kind: str = "", seed_id: str = "", cid: str = "",
        query: str = "", hops: int = 1, budget: int = 8,
        rand_seed=None, reinforce: bool = False) -> dict:
    """走一步（默认一跳），每一步 = 选一个中继 + 把它身上的条目带出来。

    两个变量，别混：
    - **位置**：现在站在哪个节点上（每步都前进）。
    - **话题锚**：现在的话题向量。经过**人/群**时锚不动（翻旧账），经过**话题**时锚换成它。
    """
    now = int(time.time())
    rng = random.Random(rand_seed)
    explicit = bool(seed_kind and seed_id)
    seed = _resolve_seed(con, seed_kind, seed_id)
    if seed is None and not explicit:
        seed = _seed_from_query(con, query, cid)
    if not seed:
        # 给了确定的锚却找不到 → seed_missing；没给锚又找不到 → no_seed。两种让人排查时不至于混
        return {"items": [], "seed": None, "reason": "seed_missing" if explicit else "no_seed"}
    if nodes.strength_of(con, seed[0], seed[1], now) <= 0:
        return {"items": [], "seed": None, "reason": "seed_missing"}

    anchor = _vec_or_none(con, seed[0], seed[1])
    anchor_kind = seed[0]
    pos = seed
    pos_path = [nodes.label(con, *seed)]
    seen = {seed}
    used_relays: set = set()   # 走过的人/话题不再走第二遍（否则第二跳原路返回）
    out: list[dict] = []
    rounds = max(1, int(hops))
    per_round = max(1, int(budget)) if rounds == 1 else max(1, int(budget) // rounds)

    for depth in range(1, rounds + 1):
        cands: dict = {}
        # 一段经历挂的原话可能几十条，邻居上限给大一点，别把"在场的人"挤掉
        nb_cap = NEIGHBOR_CAP if pos[0] != "episode" else 200
        for nb in LINKS.neighbors(con, pos[0], pos[1], limit=nb_cap):
            _collect(con, nb, cid, seen, cands, now, prefix=pos_path)
        if not cands:
            break

        # ① 算语义：先算完，门放在按中继分组之后再关（不同中继守不同的门）
        scored = []
        for item in cands.values():
            if item["strength"] < MIN_STRENGTH:
                continue
            vec = _vec_or_none(con, item["kind"], item["id"])
            item["topic"] = _topic(anchor, vec)
            item["vec"] = vec
            scored.append(item)
        if not scored:
            break

        # ② 按中继分组：一个中继算一个候选，分数 = 中继权重 × 话题贴不贴
        #    门对所有中继都关（经过人或话题都要沾边）——放开人这条会把她从"他睡到下午三点"
        #    带到"明日方舟新活动"（余弦 0.30~0.39），那正是她上次报的跑题。
        #    但**跨类型**要松一档：经历是叙述句、记忆是短语，同一件事也只有 ~0.52。
        groups: dict = {}
        for item in scored:
            key = item["relay"] or ("item",) + pos
            group = groups.setdefault(key, {"relay": key, "items": []})
            group["items"].append(item)

        kept: dict = {}
        for key, group in groups.items():
            if key in used_relays:
                continue
            topics = [i["topic"] for i in group["items"] if i["topic"] is not None]
            cut = max(topics) - TOPIC_WINDOW if topics else None
            items = []
            for i in group["items"]:
                if i["topic"] is None or cut is None:
                    items.append(i)          # 没有向量（原话）或锚不明确：按结构放过
                    continue
                floor = TOPIC_MIN - (CROSS_TYPE_SLACK if anchor_kind != i["kind"] else 0.0)
                if i["topic"] >= max(floor, cut):
                    items.append(i)
            if items:
                group["items"] = items
                kept[key] = group
        groups = kept
        if not groups:
            break
        for key, group in groups.items():
            r_kind, r_id = key[0], key[1]
            best_topic = max((i["topic"] for i in group["items"] if i["topic"] is not None), default=None)
            factor = NO_VEC_PENALTY if best_topic is None else 0.4 + 0.6 * best_topic
            if r_kind == "entity":
                relay_strength = nodes.strength_of(con, "entity", r_id, now)
            else:
                relay_strength = max(i["strength"] for i in group["items"])
            group["topic"] = best_topic
            group["score"] = max(1e-6, relay_strength * factor)
            group["score"] = round(group["score"], 3)

        picked_relay = _sample(list(groups.values()), rng, 1)[0]
        used_relays.add(picked_relay["relay"])
        r_kind, r_id = picked_relay["relay"][0], str(picked_relay["relay"][1])
        for item in picked_relay["items"]:
            item["score"] = item["strength"] * (
                NO_VEC_PENALTY if item["topic"] is None else 0.4 + 0.6 * item["topic"]
            )
        chosen = _sample(
            sorted(picked_relay["items"], key=lambda i: -i["score"]), rng, per_round
        )
        for item in chosen:
            if (item["kind"], item["id"]) in seen:
                continue
            seen.add((item["kind"], item["id"]))
            factor = NO_VEC_PENALTY if item["topic"] is None else 0.4 + 0.6 * item["topic"]
            out.append({
                "kind": item["kind"],
                "id": item["id"],
                "score": round(item["strength"] * (HOP_DECAY ** (depth - 1)) * factor, 3),
                "topic": None if item["topic"] is None else round(item["topic"], 3),
                "path": item["path"],
            })
            if reinforce:
                nodes.reinforce(con, item["kind"], item["id"], now)

        # ③ 位置前进（站到刚想到的那条上）；锚只在**经过话题**时换，经过人时不动
        pos = (chosen[0]["kind"], chosen[0]["id"])
        pos_path = list(chosen[0]["path"])
        if r_kind == "entity" and _relay_kind(con, "entity", r_id) == "concept":
            vec = _vec_or_none(con, pos[0], pos[1]) or _vec_or_none(con, "entity", r_id)
            if vec is not None:
                anchor, anchor_kind = vec, pos[0]

    out.sort(key=lambda x: -x["score"])
    if out:
        log("info", "associate", cid=cid, seed=seed[1], hops=int(hops),
            items=[(i["kind"], i["id"][:12], i["score"]) for i in out[:5]])
    return {
        "items": out[: max(1, int(budget))],
        "seed": {"kind": seed[0], "id": seed[1], "label": nodes.label(con, *seed)},
        "scanned": len(seen),
    }


def _collect(con, nb: dict, cid: str, seen: set, cands: dict, now: int, prefix=None) -> None:
    """把邻居收进候选，并记下"它挂在哪个中继上"（人选的中继就是下一步站的地方）。"""
    kind, node_id, at = nb["kind"], str(nb["id"]), nb["at"]
    if (kind, node_id) in seen:
        return
    if kind != "entity":
        if kind not in ITEM_KINDS or not _visible(con, kind, node_id, cid):
            return
        cands[(kind, node_id, None)] = {
            "kind": kind, "id": node_id, "at": at, "relay": None,
            "strength": nodes.strength_of(con, kind, node_id, now),
            "path": list(prefix or []) + [nodes.label(con, kind, node_id)],
        }
        return
    relay = (kind, node_id)
    relay_label = nodes.label(con, kind, node_id)
    # 一个人身上可能挂着几百条边；这里放宽到 200，再按 at 取最近的那批
    for item in LINKS.neighbors(con, kind, node_id, limit=RELAY_ITEM_CAP):
        i_kind, i_id = item["kind"], str(item["id"])
        if i_kind not in ITEM_KINDS or (i_kind, i_id) in seen:
            continue
        if not _visible(con, i_kind, i_id, cid):
            continue
        strength = nodes.strength_of(con, i_kind, i_id, now)
        prev = cands.get((i_kind, i_id, relay))
        if prev is None or strength > prev["strength"]:
            cands[(i_kind, i_id, relay)] = {
                "kind": i_kind, "id": i_id, "relay": relay, "strength": strength,
                "path": list(prefix or []) + [relay_label, nodes.label(con, i_kind, i_id)],
            }
