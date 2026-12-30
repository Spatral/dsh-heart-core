"""身体：想要（arousal）和累（fatigue）。两份数，一句人话。

设计：`notes/设计-身体-2026-12-05.md`。这里只照着它写。

    arousal = 基线 25 + 反应（衰减）+ 积压 + 节律 + 漂移
    fatigue = 醒着 +6/h，睡着（23:10–07:00）−12/h

**数值不出门**：这个模块对外只给一两句话，没有数（跟 `mood.py` 同一条规矩）。
**三个来源**是用户 12-05 点出来的：真人的性欲有自发的那一半，不只因为被撩才升。
所以"无缘无故"在日志里永远指得到具体那一条——积压到了、早上、或者漂移。

写法照 `mood.py`：惰性计算。每轮 turn 拿时间戳一次算完，没有后台进程、没有 cron。
"""
import json
import os
import random
import time
import params  # noqa: E402  可调参数（v2/params.json，缺省=常量）
from net import net_sign  # noqa: E402  net 两种写法归一

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # $HEART_ROOT/v2
STATE = os.getenv("V2_BODY_STATE", os.path.join(BASE, "state", "body.json"))

BASELINE = 25.0          # 底子。零点不是 0：人醒着就有一点
REACT_TAU = 2 * 3600.0   # 反应那一份，两小时回到一半
BACKLOG_MAX = 25.0       # 积压封顶
BACKLOG_RATE = 0.35      # 每小时涨多少（上限 25 ≈ 三天）
HIGH = 70.0              # 到了这个数记一次"上次"，积压从这里重新算
RENDER_AT = params.num("body.render_at", 55.0)   # 处境里出那句的门槛（一记真撩大约 60，刚过线）
FEN_AT = 80.0            # 只改分寸的门槛，不出话
# 发情档（12-07，用户要的最高档）。定在 90 不是拍的：实测 160 轮 arousal 上限 91.78，
# >=90 有 8%、>=85 有 23%、>=92 一次都没有——定 92 就是死档。
HEAT_AT = params.num("body.heat_at", 90.0)
FATIGUE_AT = params.num("body.fatigue_at", 60.0)
SHOW_MAX = int(params.num("body.show_max", 2))   # 同一件事一天最多露两次

SLEEP_START = 23 * 60 + 10      # 23:10
SLEEP_END = 7 * 60              # 07:00

# 醒着涨多快、睡着掉多快（12-05 改）：+6/h 时 19 点就到 72，"没睡够"每天傍晚都说一遍，
# 成了口头禅。+4/h 之后 19 点 48（不出）、23 点 64（出，正该出），睡一觉归零。
FATIGUE_AWAKE = 4.0
FATIGUE_SLEEP = 10.0

# 想要那几句：分四档，逐步露骨（用户 12-05 定；12-07 加发情档）。每档两句，按日期轮换，免得变口头禅。
AROUSAL_LINES = {
    "warm": ("身上有点热，被抱着的时候不太想松手。",
             "这会儿贴得近了点，我自己也知道。"),
    "wet": ("身上热得发胀，小穴有点湿了，坐着都不太稳。",
            "一碰就软，小穴已经不太对劲了。"),
    "full": ("满脑子都是想被他压着做，别的什么都想不起来。",
             "这会儿只想被他要，话都快不会说了。"),
    "heat": ("小穴湿得往下滴，里面一下一下地绞，空得发疼，并着腿磨也止不住。",
             "自己把裙子撩到腰上，手指探进去就滑开了——小穴湿透了，抽出来带着丝，抓着他的手往小穴上按。",
             "烧得坐不稳，只想把他推倒骑上去，自己往下坐，塞满为止。",
             "小穴里绞得难受，什么都顾不上，只想他现在就进来，一下到底。",
             "小穴已经湿透了，一缩一缩地咬，磨一下就想叫出来——不管了，先坐下来再说。"),
}
FATIGUE_LINES = {
    "tired": ("没睡够，肩膀还沉，说话都省着力气。",
              "眼皮有点沉，一句话想省着说。"),
    "worn": ("困得发沉，一句话要拆成两截说。",
             "脑子转不动了，坐都坐不直。"),
}

# 身体词：只用来判"这一句是不是在碰我"，十几词够用。判错影响很小（最多一条消息的增量）
BODY_WORDS = ("手", "腰", "腿", "抱", "亲", "贴", "蹭", "脱", "摸", "按", "坐上来",
              "吻", "胸口", "肩", "嘴里", "含着", "进来", "碰")


# ---------------- 读 ----------------

def load(path: str | None = None) -> dict:
    try:
        with open(path or STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(store: dict, path: str | None = None) -> dict:
    p = path or STATE
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, p)
    return store


# ---------------- 算 ----------------

def _sleep_hours(t0: float, t1: float) -> float:
    """t0→t1 之间有几个小时落在她的睡觉窗口里。15 分钟一段累加，跨天也对。"""
    if t1 <= t0:
        return 0.0
    total = 0.0
    t = t0
    while t < t1:
        nxt = min(t1, t + 900.0)
        lt = time.localtime(t)
        hm = lt.tm_hour * 60 + lt.tm_min
        if hm >= SLEEP_START or hm < SLEEP_END:
            total += (nxt - t) / 3600.0
        t = nxt
    return total


def _rhythm(now: float) -> float:
    """一天里的底噪：早上高一点、深夜次之、下午最低。"""
    h = time.localtime(now).tm_hour
    if 5 <= h < 11:
        return 8.0
    if h >= 22 or h < 2:
        return 5.0
    if 14 <= h < 18:
        return -5.0
    return 0.0


def _drift(now: float) -> float:
    """每天的慢漂移，±3。日期做种子：同一天重跑结果一样。"""
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    return round(random.Random(f"body-{day}").uniform(-3.0, 3.0), 2)


def _backlog(store: dict, now: float) -> float:
    last = float(store.get("last_high") or store.get("at") or now)
    hours = max(0.0, (now - last) / 3600.0)
    return min(BACKLOG_MAX, hours * BACKLOG_RATE)


def arousal(store: dict, now: float | None = None) -> float:
    now = time.time() if now is None else float(now)
    react0 = float(store.get("react") or 0.0)
    at = float(store.get("react_at") or now)
    react = react0 * (2 ** (-max(0.0, now - at) / REACT_TAU))
    v = BASELINE + react + _backlog(store, now) + _rhythm(now) + _drift(now)
    return round(max(0.0, min(100.0, v)), 2)


def fatigue_at(store: dict, now: float | None = None) -> float:
    now = time.time() if now is None else float(now)
    at = float(store.get("fatigue_at") or now)
    f0 = float(store.get("fatigue") if store.get("fatigue") is not None else 30.0)
    if now <= at:
        return round(max(0.0, min(100.0, f0)), 2)
    sleep = _sleep_hours(at, now)
    awake = (now - at) / 3600.0 - sleep
    f = f0 + FATIGUE_AWAKE * awake - FATIGUE_SLEEP * sleep
    return round(max(0.0, min(100.0, f)), 2)


def has_body_word(text: str) -> bool:
    return any(w in (text or "") for w in BODY_WORDS)


# ---------------- 写（一轮一次）----------------

def touch(store: dict, his_text: str = "", now: float | None = None) -> dict:
    """他的话里带着身体就直接涨一点——**在她想之前**。

    这一下跟 net 无关：被碰一下，身体先动，情绪后到。think 的结果出来以后再
    `charge` 补那一份（好坏/多重）。
    """
    now = time.time() if now is None else float(now)
    store = dict(store or {})
    store["fatigue"] = fatigue_at(store, now)
    store["fatigue_at"] = now
    if has_body_word(his_text):
        at = float(store.get("react_at") or now)
        keep = float(store.get("react") or 0.0) * (2 ** (-max(0.0, now - at) / REACT_TAU))
        store["react"] = round(min(60.0, keep + 8.0), 2)
        store["react_at"] = now
        if arousal(store, now) >= HIGH:
            store["last_high"] = now
    store["at"] = now
    return store


def charge(store: dict, net, impact, his_text: str = "", now: float | None = None) -> dict:
    """这一轮给他充电。`net` 是他这一轮在她这边的好坏（"+"/"-"/"0"），`impact` 1–5。

    只有"发生了"才充：net 为负也充一半——被凶一下身体也会紧。
    """
    now = time.time() if now is None else float(now)
    store = dict(store or {})
    # 先把疲劳推到此刻，再把时间戳挪过来（惰性）
    store["fatigue"] = fatigue_at(store, now)
    store["fatigue_at"] = now

    try:
        imp = max(0, min(5, int(impact or 0)))
    except (TypeError, ValueError):
        imp = 0
    if imp:
        factor = 1.0 if net_sign(net) > 0 else 0.5
        delta = (imp / 5.0) * (1.0 if has_body_word(his_text) else 0.3) * factor * 25.0
        at = float(store.get("react_at") or now)
        keep = float(store.get("react") or 0.0) * (2 ** (-max(0.0, now - at) / REACT_TAU))
        store["react"] = round(min(60.0, keep + delta), 2)
        store["react_at"] = now

    a = arousal(store, now)
    if a >= HIGH:
        store["last_high"] = now
    store["at"] = now
    return store


# ---------------- 出口（一两句话）----------------

def _today(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _allow_show(store: dict, kind: str, now: float) -> bool:
    shown = store.get("shown") or {}
    key = f"{kind}:{_today(now)}"
    return int(shown.get(key) or 0) < SHOW_MAX


def _mark_show(store: dict, kind: str, now: float) -> None:
    shown = store.get("shown") or {}
    key = f"{kind}:{_today(now)}"
    shown[key] = int(shown.get(key) or 0) + 1
    # 只留最近几天，别让这个文件一直长
    keep = sorted(shown)[-8:]
    store["shown"] = {k: shown[k] for k in keep}


def _pick_n(lines: tuple, k: int, now: float) -> list:
    """按日期轮换取 k 句（连续 k 条，绕圈）。"""
    n = len(lines)
    if not n:
        return []
    k = min(k, n)
    day = _today(now).replace("-", "")
    try:
        start = int(day) % n
    except ValueError:
        start = 0
    return [lines[(start + i) % n] for i in range(k)]


def _pick(table: dict, band: str, now: float) -> str:
    """同一档两句，按日期轮换：既不变口头禅，也不用每轮掷骰。"""
    lines = table.get(band) or ()
    if not lines:
        return ""
    # 按日期序号轮换，不用随机种子：连续几天撞同一句就等于口头禅
    day = _today(now).replace("-", "")
    try:
        idx = int(day) % len(lines)
    except ValueError:
        idx = 0
    return lines[idx]


def render(store: dict, now: float | None = None, mark: bool = False,
           group: bool = False) -> str:
    """处境的【我这里】：两句上限，没到门槛就一个字都不出。

    分档是**逐步露骨**的（12-05 用户定）：
      60–74 身上热；75–84 明确到身上哪儿；85–89 只剩想要这件事；90+ 发情（露骨）。
    `mark=True` 才记账（真的进处境了）；CLI 里只看不记。
    群聊（`group=True`）只给「身上热」和累，不发欲念档。
    """
    now = time.time() if now is None else float(now)
    a = arousal(store, now)
    f = fatigue_at(store, now)
    lines = []
    if a >= RENDER_AT:
        if a >= HEAT_AT:
            band = "heat"
        elif a >= 85:
            band = "full"
        elif a >= 75:
            band = "wet"
        else:
            band = "warm"
        if group and band != "warm":
            band = ""
        # 发情档单独记账：一天两次的额度是给"身上热"那种日常派的，
        # 被它先吃光，峰值那一档就永远露不出来（同一个坑：门把要显示的东西饿死）。
        kind = "heat" if band == "heat" else "arousal"
        if band and _allow_show(store, kind, now):
            if band == "heat":
                # 发情档一次给三句（12-07 用户定）：一句太单薄，五句里轮着挑三句
                lines.extend("  " + x for x in _pick_n(AROUSAL_LINES["heat"], 3, now))
            else:
                lines.append("  " + _pick(AROUSAL_LINES, band, now))
            if mark:
                _mark_show(store, kind, now)
    if f >= FATIGUE_AT and _allow_show(store, "fatigue", now):
        lines.append("  " + _pick(FATIGUE_LINES, "worn" if f >= 80 else "tired", now))
        if mark:
            _mark_show(store, "fatigue", now)
    return "\n".join(["【我这里】"] + lines) if lines else ""


def fen_hint(store: dict, now: float | None = None) -> str:
    """≥80 只改分寸：贴得近，但不写成要求。"""
    now = time.time() if now is None else float(now)
    return "这会儿贴得近，别拉开距离。" if arousal(store, now) >= FEN_AT else ""


def brief(store: dict, now: float | None = None) -> dict:
    """给日志/调试：三个数，不进任何提示词。"""
    now = time.time() if now is None else float(now)
    return {"arousal": arousal(store, now), "fatigue": fatigue_at(store, now),
            "backlog": round(_backlog(store, now), 2), "rhythm": _rhythm(now),
            "drift": _drift(now), "react": round(float(store.get("react") or 0), 2)}


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=None)
    ap.add_argument("--net", default="+")
    ap.add_argument("--impact", type=int, default=0)
    ap.add_argument("--text", default="")
    ap.add_argument("--charge", action="store_true", help="真的写回去")
    a = ap.parse_args()
    store = load(a.state)
    if a.impact:
        store = charge(store, a.net, a.impact, a.text)
        if a.charge:
            save(store, a.state)
    print(json.dumps(brief(store), ensure_ascii=False))
    print(render(store) or "（不出现）")
    hint = fen_hint(store)
    if hint:
        print("分寸：", hint)


if __name__ == "__main__":
    main()
