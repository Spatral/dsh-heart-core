"""给心情充电：这一轮到底记什么。

规则唯一来源：`think-形状-2026-11-27.md` §3.1 那张表。这里只是把它写成代码。

| 这一轮 | valence | 强度 |
|---|---|---|
| 账结算 `settled`（他做到了） | + | `surprise=none`→strong／`partial`→mid／`matched`→weak |
| 账结算 `given_up`（她不再指望） | − | **按归因分**：他+能→strong（愤怒）／他+不能→weak（无助）／我+能→mid（内疚）／我+不能→mirror 时 mid（羞耻）否则 weak／不怪→weak |
| 没结果（`loop` 空） | 按 `<记>` 的 `net` + `impact` | impact 1–2 weak／3 mid／4–5 strong |
| `net=0` | 不充 | — |

**同一件事只充一次**：结算那一轮用结算表，**不再叠加** think 的 `impact`——
不然"他做到了"这件事会被算两次（think 的落差一次、账务一次）。
"""
from net import net_sign

STRENGTH_3 = ("weak", "mid", "strong")


def strength_of_impact(impact) -> str:
    """1–5 → 三档。和 `mood.STRENGTH` 的三个键对应。"""
    try:
        n = int(impact or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return "weak"
    if n <= 2:
        return "weak"
    if n == 3:
        return "mid"
    return "strong"


def strength_of_surprise(surprise) -> str:
    """意不意外决定多疼：完全没想到 = strong，对上 = weak。"""
    s = str(surprise or "").strip().lower()
    if s == "none":
        return "strong"
    if s == "partial":
        return "mid"
    return "weak"          # matched / 空


def _settle_negative(tags: dict, mirror: bool) -> tuple:
    """账没兑现时的疼法：看这事怪谁、他那侧改不改得动。

    表抄自 `ops/workspace/affect-model/affect_model.py:180` 的 `name_emotion()`
    （`#273`/`#280` 定的 2×2），只把它落成 (valence, strength)：
      他+能   → 愤怒  strong   他本可以
      他+不能 → 无助  weak     他做不到
      我+能   → 内疚  mid      我本可以
      我+不能 → 羞耻  mid（涉及镜像）/ 自我厌恶 weak
      不怪    → 焦虑  weak     自由浮动
    12-06 用户定：羞耻 mid，不跟愤怒一样重——认错不该比被辜负更疼。
    """
    locus = str(tags.get("locus") or "").strip().lower()
    control = str(tags.get("control") or "").strip().lower()
    if locus == "other" and control == "controllable":
        return -1, "strong"
    if locus == "other":
        return -1, "weak"
    if locus == "self" and control == "controllable":
        return -1, "mid"
    if locus == "self":
        return -1, "mid" if mirror else "weak"
    return -1, "weak"


_UP = {"weak": "mid", "mid": "strong", "strong": "strong"}
_DOWN = {"strong": "mid", "mid": "weak", "weak": "weak"}


def _settle_missed(tags: dict, acct_impact: int = 0) -> tuple:
    """他没来（12-12）：`#378` 四格表里"坏"那一列，系统里一直缺的那一格。

    强度先由 `surprise` 定（意不意外管多疼），再由归因修正：
      他+能   → 升一档（他本可以，却没来）——"怨"
      他+不能 → 降一档（他也没办法）——"认了"
      我/不怪 → 不动（内疚/焦虑本身已经是负的）
    `surprise=matched`（我早猜到他不会）→ weak，就是"失望：不疼，但沉"。
    """
    s = strength_of_surprise(tags.get("surprise"))
    # 账的重量：开账那一刻定的"这事多重"。他忘了买面包和他忘了来接我，意外度一样，
    # 疼不该一样。结算轮的 tags.impact 已经被结果污染，不能用，取账里那一份。
    imp = int(acct_impact or 0)
    if imp >= 4:
        s = _UP[s]
    elif imp and imp <= 1:
        s = _DOWN[s]
    locus = str(tags.get("locus") or "").strip().lower()
    control = str(tags.get("control") or "").strip().lower()
    if locus == "other":
        if control == "controllable":
            s = _UP[s]
        elif control == "uncontrollable":
            s = _DOWN[s]
    return -1, s


def pick(tags: dict, acct_ok: bool, mirror: bool = False, acct_impact: int = 0) -> tuple:
    """这一轮给 mood 的一次充电。返回 (valence, strength) 或 None（不充）。

    `acct_ok`：处境里确实挂着一笔账（结算才有意义）。
    `mirror`：她心里有没有"他眼里的我"那一句——决定羞耻还是自我厌恶。
    `acct_impact`：账里存的那件事多重（开账时定的，不是这一轮的 impact）。
    """
    tags = tags or {}
    loop = str(tags.get("loop") or "").strip().lower()
    sign = net_sign(tags.get("net"))
    if acct_ok and loop == "settled":
        # ②−① 的符号：他给的是不是她要的。他说"不去"也走 settled（他给了准话，
        # `#338`），但那不是好消息——这一轮 think 的 net 是负的，就按负的算。
        # 以前这里写死 +1，"他拒绝"被记成好事。
        return (-1 if sign < 0 else 1), strength_of_surprise(tags.get("surprise"))
    if acct_ok and loop == "missed":
        return _settle_missed(tags, acct_impact)
    if acct_ok and loop == "given_up":
        return _settle_negative(tags, mirror)
    if sign:
        return sign, strength_of_impact(tags.get("impact"))
    return None
