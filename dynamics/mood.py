"""心情（mood）：半衰期加权的效价累积。

两条硬约束：
1. **数值不出门**——这个模块对外只有一句话，没有数。
2. **双速是同一个公式的两个半衰期**——fast 6h（此刻），slow 7d（这几天的底色）。
   不需要两套代码，Sentipolis 的 dual-speed 就是这个形状。

公式（Sentipolis 2026 / arXiv 2601.18027 的衰减形式 + 一个中性锚）：
    w_i = 强度_i · 2^(−Δt_i / T½)
    s   = Σ(v_i · w_i) / (Σ w_i + W_BASE)       s ∈ [−1, +1]

**W_BASE 是必须的**：纯加权平均在只有一个事件时恒等于该事件，
衰减再多也不变 —— 心情永远不会回到平常。加一个中性锚之后，
所有事件都衰减到看不见时 s → 0（平常）。这就是大框架里的"设定点"。
"""
import json
import time

import params  # noqa: E402  可调参数（v2/params.json，缺省=下面这些常量）

HALF_LIFE_FAST = params.num("mood.fast_h", 6.0) * 3600.0    # 此刻的心情，半天回到一半
HALF_LIFE_SLOW = params.num("mood.slow_d", 7.0) * 86400.0   # 这几天的底色，一周回到一半

# 强度只有三档。档位多了等于在给数值，而数值不可靠（ops.db #288）
STRENGTH = {"strong": 3.0, "mid": 1.5, "weak": 0.6}

# 中性锚：设定点把心情往回拉的力度。它决定两件事：
#   ① 心情回落到平常的速度；② 一次事件能推多远。
# 3.0 是结构下限，不是调出来的：**三档强度必须给出三种说法**。
#   W_BASE=1.0 时 mid(−0.60) 和 strong(−0.75) 都渲染成"心里堵得慌"，强度这一维就白设了。
W_BASE = 3.0

# 对外只有这几句话。不给小数、不给百分比、不给档位编号
# 七档，正负对称。为什么必须这么细：三档强度要能给出三种说法，
# 五档时 mid(−0.33) 和 weak(−0.17) 会撞在同一个词上，强度这一维就白设了。
LADDER = [
    (0.45, "挺高兴"),
    (0.30, "心里暖暖的"),
    (0.15, "还好"),
    (-0.15, "平常"),
    (-0.30, "有点闷"),
    (-0.45, "不太痛快"),
]

# 判分标尺的开口线（`#387` 死区）：只有 |fast| 到这儿，才把"这几天一直…"那句
# 放进 think 的处境。中间档不给标尺——否则上一轮的心情会把这一轮的 impact 推重，
# 而这一轮的 impact 又去加重心情（闭环）。
RULER_EDGE = 0.45


def _weighted(events, now, half_life):
    """半衰期加权平均。没有事件就是 0（平常）。"""
    num = 0.0
    den = W_BASE          # ← 中性锚：没有事件时 s = 0
    for e in events:
        dt = max(0.0, now - float(e["t"]))
        w = float(e["k"]) * 2.0 ** (-dt / half_life)
        num += float(e["v"]) * w
        den += w
    return num / den


def render(s):
    """s ∈ [−1,1] → 一句话。"""
    for threshold, text in LADDER:
        if s >= threshold:
            return text
    return "心里堵得慌"


def add(store, valence, strength="mid", now=None):
    """记一次情绪冲击。

    valence: +1 / 0 / −1（符号，不是数值——数值只有符号有用）
    strength: strong / mid / weak
    """
    if strength not in STRENGTH:
        raise ValueError(f"strength 只能是 {list(STRENGTH)}")
    if valence not in (-1, 0, 1):
        raise ValueError("valence 只能是 -1 / 0 / +1")
    now = time.time() if now is None else now
    if valence == 0:
        # 中性冲击不入账。记了会顶进分母，等于"没感觉的事把心情冲淡了"——
        # 而没感觉的事应该什么都不改变。
        return store
    store.setdefault("events", []).append(
        {"t": now, "v": int(valence), "k": STRENGTH[strength]}
    )
    return store


def prune(store, now=None, keep_days=30):
    """丢掉早就衰减到看不见的。不删的话文件会一直长。"""
    now = time.time() if now is None else now
    cut = now - keep_days * 86400
    store["events"] = [e for e in store.get("events", []) if float(e["t"]) >= cut]
    return store


def line(store, now=None):
    """给她注入的那一句话。**只有这一句出门。**"""
    now = time.time() if now is None else now
    evs = store.get("events", [])
    fast = _weighted(evs, now, HALF_LIFE_FAST)
    return render(fast)


def ruler_for(fast: float):
    """标尺的正文：**只说"怎么判轻重"，不重复七档那句**。

    早先的写法是「这几天心里一直堵着…」，两个毛病（11-29 改）：
      ① 这个数是用 `HALF_LIFE_FAST`（6 小时）算的，说「这几天」把 fast 当成了 slow；
      ② 负端那句话跟七档最底一档（`心里堵得慌`）撞词，同一块里说了两遍同一件事。
    现在只留判分后果那一句，时间交给上一行的七档。
    """
    if fast <= -RULER_EDGE:
        return "一点小事都显得重。"
    if fast >= RULER_EDGE:
        return "小磕碰不太往心里去。"
    return None


def ruler(store, now=None):
    """判分的标尺：**只在两端开口**（`#387` 的死区）。

    `line()` 每轮都给（她的语气需要分档）；`ruler()` 只在 |fast| ≥ `RULER_EDGE` 时
    给一句，其余返回 None——中间档不许拿心情去推 `impact`，否则上一轮的心情会把
    这一轮的判定推重，这一轮的 impact 又去加重心情（`ops.db #387`）。

    返回的是一句给「我」看的话，只进 think 的处境，不进对话。
    """
    now = time.time() if now is None else now
    return ruler_for(_weighted(store.get("events", []), now, HALF_LIFE_FAST))


def bias(store, now=None):
    """给检索用的偏置：这几天的底色偏正还是偏负。

    返回 −1 / 0 / +1。她读不到这个数，它只决定检索往哪边偏（mood-congruent）。
    """
    now = time.time() if now is None else now
    slow = _weighted(store.get("events", []), now, HALF_LIFE_SLOW)
    if slow >= 0.15:
        return 1
    if slow <= -0.15:
        return -1
    return 0


# ---------- 演示 ----------

if __name__ == "__main__":
    now = time.time()
    st = {}
    # 三次弱的不如一次强的 —— 强度压过数量
    for _ in range(10):
        add(st, -1, "weak", now=now - 3600)
    print("十次弱负：", line(st, now))
    add(st, +1, "strong", now=now - 600)
    print("加一次强正：", line(st, now))
    # 时间会磨平
    print("六小时后：", line(st, now + 6 * 3600))
    print("一周后：  ", line(st, now + 7 * 86400))
    print("底色 bias：", bias(st, now), "（+1 偏正 / 0 平 / −1 偏负）")
