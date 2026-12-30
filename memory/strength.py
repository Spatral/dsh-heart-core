"""记忆强度：S（寿命，天）、鲜度、阶。

一个文件只干一件事：**给定 (S, S_at, stage, now)，算出这条记忆现在多不记得、
以及按现在的规则它该压到第几档。** 不读写数据库——调用方给数、拿数。

公式和常数整条抄 FSRS（来源 `ops/notes/调研-FSRS调度源码-2026-11-24.md`）：

    鲜度   R = (1 + FACTOR·t/S)^(−DECAY)
           FACTOR = 0.9^(−1/DECAY)，t 是"距上次 S 更新过了几天"
           所以 t = S 时 R = 0.9

阈值不看 R，只看比值：

    R < dr  ⟺  t/S > K(dr)，   K(dr) = (dr^(−1/DECAY) − 1) / FACTOR

`K` 的单位是"活过几个 S"，所以判断是一次乘法：`t > K[stage] × S`。
递增间隔是幂律自带的（K 之间 1.0 → 3.32 → 9.28），不用手排。

**存的是 S，不是鲜度。** S 自己不衰减，只在事件（写下来 / 被想起）时变；
鲜度是任何时刻现算的比值，算完就扔（`ops.db #334`）。

参数全部挂起（`#279`）：`S0_*`、`ALPHA`、`BETA` 都是占位值，
等影子跑出真实分布再回推。改这里不影响任何行为——现在只有影子脚本在读它。
"""
from __future__ import annotations

import math

# ---- FSRS-6 的常数（那份源码里 w[20]）----
DECAY = 0.1542
FACTOR = 0.9 ** (-1.0 / DECAY) - 1.0

# ---- 四道线：dr 越大越早触发 ----
STAGE_DR = (0.90, 0.80, 0.70)   # 压档的三道
DELETE_DR = 0.50                # 最后一道：删

S_MAX = 36500.0                 # 寿命硬顶（FSRS 的 maximum_review_interval）

# ---- 占位参数（`#279` 挂起，等影子数据回推）----
# S0 锚在旧阶梯的第一道线上：一个 impact=3 的 episode 活 30 天。
# 这不是结论，是先给一个和旧形状同量级的起点，否则影子跑出来的分布没法对照。
S0_PER_IMPACT = 10.0            # episodes：S0 = impact × 这个数（天）
UNKNOWN_IMPACT = 3              # impact=0（老数据没标）按中等算，不按"最轻"算
S0_MEMORY = 30.0                # memories 没有 impact，给个基准（天）
ALPHA = 1.0                     # 召回增益的系数
BETA = 1.0                      # 召回增益随 (1−R) 的陡峭度
S_DAMP = 0.1666                 # 增益随 S 递减（FSRS 的 w9）


def k_of(dr: float) -> float:
    """鲜度掉到 dr 时，已经活过了几个 S。"""
    return (dr ** (-1.0 / DECAY) - 1.0) / FACTOR


K = tuple(k_of(dr) for dr in STAGE_DR)   # (1.0, 3.32, 9.28)
K_DEL = k_of(DELETE_DR)


def freshness(strength: float, strength_at: int, now: float) -> float:
    """此刻的鲜度 R∈(0,1]。没存过 S（S<=0）返回 0.0——不是"想不起来"，是"没有数据"，

    调用方该在没值时补一个 S0（`nodes.strength_of` 就是这么做的），别拿 0 当真值去排。
    """
    s = float(strength or 0.0)
    if s <= 0:
        return 0.0
    days = max(0.0, (float(now) - float(strength_at or now)) / 86400.0)
    return (1.0 + FACTOR * days / s) ** (-DECAY)


def elapsed_days(strength_at: int, now: float) -> float:
    return max(0.0, (float(now) - float(strength_at or now)) / 86400.0)


def due_stage(strength: float, strength_at: int, stage: int, now: float) -> int:
    """按现在的规则，这条该压到第几档（只增）。"""
    s = float(strength or 0.0)
    if s <= 0:
        return int(stage or 0)
    t = elapsed_days(strength_at, now)
    got = int(stage or 0)
    for i, k in enumerate(K):
        if got <= i and t > k * s:
            got = i + 1
    return got


def is_deletable(strength: float, strength_at: int, stage: int, now: float) -> bool:
    """走到最后一档、而且活得超过了 K_DEL 个 S：该删。"""
    if int(stage or 0) < len(K):
        return False
    s = float(strength or 0.0)
    return s > 0 and elapsed_days(strength_at, now) > K_DEL * s


def recall(strength: float, strength_at: int, now: float, depth: float = 3.0) -> tuple[float, int]:
    """被想起一次：返回新的 (S, S_at)。

    抄 FSRS 的成功更新，去掉打分那套：
        S' = S × (1 + ALPHA·(11−D)·S^(−S_DAMP)·(e^((1−R)·BETA) − 1))

    它自带两个我们要的性质：
      · 刚想起来过 → R≈1 → 括号里≈0 → 几乎不涨（同一段里说三遍等于一次）
      · 隔得越久   → R 越小 → 涨得越多（间隔效应）
    `depth` 是"事有多深"（1–5，即 impact）；FSRS 的 D 越大越难，我们的越深越牢，所以用 (11−D)。
    """
    s = max(0.0, float(strength or 0.0))
    if s <= 0:
        s = float(S0_MEMORY)
    r = freshness(s, strength_at, now)
    d_eff = max(1.0, min(10.0, 11.0 - float(depth or 3.0)))
    gain = ALPHA * d_eff * (s ** (-S_DAMP)) * (math.exp((1.0 - r) * BETA) - 1.0)
    return min(S_MAX, s * (1.0 + max(0.0, gain))), int(now)


def s0_of_impact(impact) -> float:
    """新写一条 episode 的初始寿命（天）。impact=0（没标）按中等算。"""
    try:
        imp = int(impact or 0)
    except Exception:  # noqa: BLE001
        imp = 0
    if imp <= 0:
        imp = int(UNKNOWN_IMPACT)
    imp = max(1, min(5, imp))
    return float(S0_PER_IMPACT) * imp
