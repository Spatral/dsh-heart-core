"""好感（bond）：她对某一个人的分量。0~100，饱和增长。

**写者只有这一个文件**（`设计-记忆图-2026-11-25.md` §30：好感的写者是情感系统，记忆只读）。
存 `v2/state/people/{qq}.json` 的 `affection`——同一份文件里还有旧引擎写的 `possess`，
**这里只改 affection / updatedAt，别的键原样不动**。

规则（用户 12-01 定的那一句：**谁让她心情好了，好感就加**）：

| 什么时候 | 怎么变 |
|---|---|
| 这一轮 `net = +`（她净感受是好的） | `+= 0.1 × impact`（impact 1–5 → 0.1–0.5；跟旧引擎 `affectionGain=0.3` 同一量级） |
| 这一轮 `net = 0` / `net = −` | **不动**（负向留白，见下） |
| 什么也不发生 | 向基线回落 |

**回落**：好感不是只涨不跌的账。没有新的正面事件时，它按半衰期回到基线（`BASE=40`、`HALF_DAYS=72`）——
跟旧引擎同一套数（`decayAffection`：base 40、half 72 天）。读的时候现算，写的时候把衰减后的值写回，
所以文件里存的是"上次那一下之后的读数"，不是永远不动的死数。

**为什么只有一个入口**：好感是关系评价，由"他让她感觉怎么样"决定，不由"她有没有说话"决定。
旧引擎的做法是每轮互动 +0.3（只看来过没有）——那样两个人只要一直聊，好感都会顶到 100，
分不出"谁让她舒服"和"谁只是话多"。所以这里只认 `net=+`。

**负向为什么留白**：`net = −` 要不要减、减多少，现在没有依据（她嘴硬、他惹她生气，
跟"这个人对她多重要"不是一回事）。先靠回落兜着，等真流量看分布再定。

**参数是占位**（0.1 / BASE 40 / 72 天都是从旧引擎的量级抄来的），等真流量再看要不要动。
"""
import json
import os
import tempfile
import time
import params  # noqa: E402  可调参数（v2/params.json，缺省=常量）
from net import net_sign  # noqa: E402  net 两种写法归一（老 think +=+ / 合思 1）

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)                      # $HEART_ROOT/v2
PEOPLE_DIR = os.getenv("V2_PEOPLE_DIR", os.path.join(V2, "state", "people"))

PER_IMPACT = params.num("bond.per_impact", 0.1)   # net=+ 时，每一点 impact 加多少（impact 3 → 0.3）
BASE = 40.0         # 回落基线（旧引擎 DRIFT.affection.base）
HALF_DAYS = 72.0    # 回落半衰期，天（旧引擎 DRIFT.affection.half）
DEFAULT = 30.0      # 没见过的人：中性偏低（旧引擎的 DEFAULTS.affection）
CAP = 100.0


def _path(qq: str) -> str:
    return os.path.join(PEOPLE_DIR, f"{str(qq).strip()}.json")


def load(qq: str) -> dict:
    try:
        with open(_path(qq), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _decayed(stored: float, updated_ms: int, now: float) -> float:
    """从 updatedAt 衰减到现在：往 `BASE` 回落，半衰期 `HALF_DAYS` 天。"""
    # updatedAt 是毫秒（旧引擎的写法），now 是秒
    at = (float(updated_ms) / 1000.0) if updated_ms else float(now)
    hours = max(0.0, (float(now) - at) / 3600.0)
    if hours <= 0:
        return max(0.0, min(CAP, float(stored)))
    k = 0.5 ** (hours / (HALF_DAYS * 24.0))
    return max(0.0, min(CAP, BASE + (float(stored) - BASE) * k))


def value(qq: str, now: float = None) -> float:
    """现在多少（0~100）——按回落算过的。读不到就是默认值，不报错。"""
    import time as _t
    now = _t.time() if now is None else now
    data = load(qq)
    try:
        stored = float(data.get("affection") or DEFAULT)
    except (TypeError, ValueError):
        return DEFAULT
    return round(_decayed(stored, int(data.get("updatedAt") or 0) or int(now * 1000), now), 2)


def save(qq: str, data: dict) -> None:
    """整份写回（原子替换）：只该由这个模块调。"""
    os.makedirs(PEOPLE_DIR, exist_ok=True)
    path = _path(qq)
    fd, tmp = tempfile.mkstemp(dir=PEOPLE_DIR, prefix=".bond-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def bump(qq: str, delta: float) -> float:
    """挪一点（先把回落算上），返回挪完之后的值。整份文件读改写一次。"""
    if not str(qq or "").strip():
        return DEFAULT
    data = load(qq)
    now = time.time()
    try:
        stored = float(data.get("affection") or DEFAULT)
    except (TypeError, ValueError):
        stored = DEFAULT
    cur = _decayed(stored, int(data.get("updatedAt") or 0) or int(now * 1000), now)
    nxt = max(0.0, min(CAP, cur + float(delta)))
    data["affection"] = round(nxt, 2)
    data["updatedAt"] = int(now * 1000)
    save(qq, data)
    return data["affection"]


def on_net(qq: str, net: str, impact: int) -> float:
    """用户的规则：谁让她心情好了，好感就加。

    net 是 think 的 `<记>.net`（+/0/−）；只有 `+` 才动，量按 impact（1–5）。
    返回挪完的值；不动的时候也返回当前值，调用方不用分支。
    """
    if net_sign(net) <= 0:
        return value(qq)
    try:
        depth = max(1, min(5, int(impact or 0) or 3))
    except (TypeError, ValueError):
        depth = 3
    return bump(qq, PER_IMPACT * depth)


if __name__ == "__main__":
    import sys
    who = sys.argv[1] if len(sys.argv) > 1 else ""
    if not who:
        sys.exit(__doc__)
    before = value(who)
    print(f"{who}: {before:.2f} → 一轮互动后 {on_turn(who):.2f}（不写回演示以外的状态，自己小心）")
