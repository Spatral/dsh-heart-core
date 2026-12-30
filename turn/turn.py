"""一轮编排（turn）：把两通道串成一轮。

    他这句话
      → ① 原话入库（`raw_add`）
      → ② 场：本场原话重放成主线 messages（他=user / 我=assistant）；上一场若还没
        收口，先把上一场写成场级 episode（source='场'），再取【上一场】
      → ③ 潜意识 appraise：从主线最新一条分出去的支线（看+记，不产出话）
      → ④ 意识 speak：继续主线（状态投影 + 依据/查无/已定）
      → ⑤ 落账：心情 / 好感 / 账（开或关）；镜像下一轮读
      → 返回：要说的话、这一句的期待、账和耗时

模型调用做成可注入的（`caller`/`chat`），所以测试里能跑假模型，不花一分钱。
    caller(kind, prompt) -> str      kind ∈ {"think", "note", "extract", ...}
"""
import copy
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
for _sub in ("situation", "think", "say", "commit", "dynamics", "memory", "recall", "bell"):
    _p = os.path.join(V2, _sub)
    if _p not in sys.path:
        sys.path.append(_p)
if V2 not in sys.path:
    sys.path.append(V2)

import subprocess  # noqa: E402
import re  # noqa: E402

import body  # noqa: E402
import charge  # noqa: E402
import extract as extract_mod  # noqa: E402
import commit as commit_mod  # noqa: E402
import closure as closure_mod  # noqa: E402  了结记录（没有 open 账也能留下“不追究”）
import expect  # noqa: E402
import gen  # noqa: E402
import mood  # noqa: E402
import scene_flow  # noqa: E402  场：主线 messages / 收场 / 上一场
import threading  # noqa: E402
import situation  # noqa: E402
import think  # noqa: E402
import person  # noqa: E402  她层入口：取记忆+两通道
import settings as v2settings  # noqa: E402

import bond  # noqa: E402
import locate  # noqa: E402  回忆第一步：先落场（12-14，recall/locate.py）
import book as book_mod  # noqa: E402  回忆册：一轮一册（12-15，#605）
try:
    import ring as ring_mod  # noqa: E402  门铃：QQ 里唯一能做的动作（12-15，#463）
except ImportError:
    ring_mod = None

THINK_BROKEN_LINE = "我的think坏了……"
# 账的三种结局（12-12 加 missed）：settled 他做到了 / missed 该来的没来 / given_up 她不等了。
# missed 不是"没结果"——它是"到点了没动静"，要充电（`#378` 四格表的"坏"那一列）。
SETTLE_OUTCOMES = ("settled", "given_up", "missed")
# 回忆专用超时（12-13）：带 since/until + 向量的查询要 8-12 秒，默认 client 的 10 秒
# 会把它掐掉——12-07 到 12-12 共 6 轮是这么白翻的（flag 里 err=TimeoutError，10.5-12.7s）。
RECALL_TIMEOUT = float(os.getenv("V2_RECALL_TIMEOUT", "25"))
# 她亲口说不问了/不追了 = 这笔账她自己放手（12-11）。只在账挂着的那一轮判。
RE_GIVEUP = re.compile(r"不问了|不追了|不催了|不问这个|不提了|这事算了|不惦记了|不问了啊|不追究|忘了就忘了")
# 影子隔离（12-02 晚）：影子里的"她说过的话"一句话都没发出去过。如果那些话进了 raw，
# 下一轮她就读回自己编的回复、接着往下编——今天一整天的窗帘就是这么转起来的。
# 所以影子只写心情和好感（她自己的状态），不写 raw、不开账、不提炼。
ISO = os.getenv("V2_SHADOW_ISO", "0").strip().lower() in {"1", "true", "yes", "on"}

MOOD_STATE = os.getenv("V2_MOOD_STATE", os.path.join(V2, "state", "mood.json"))
BODY_STATE = os.getenv("V2_BODY_STATE", os.path.join(V2, "state", "body.json"))
# QQ 不再读写 scene.json（12-23：主线原话就是动作来源）；dream/run 仍用这个路径。
SCENE_STATE = os.getenv("V2_SCENE_STATE", os.path.join(V2, "state", "scene.json"))
# 身体那句话进不进处境（12-05）：数值一直在算，出不出声等提示词那一轮再定
BODY_ON = os.getenv("V2_BODY", "0").strip().lower() in {"1", "true", "yes", "on"}
PERSONA = v2settings.persona_path()


# ---------------- 状态文件（心情）----------------

def load_mood() -> dict:
    import json
    try:
        with open(MOOD_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_mood(store: dict) -> None:
    import json
    os.makedirs(os.path.dirname(MOOD_STATE), exist_ok=True)
    tmp = MOOD_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, MOOD_STATE)


def spawn_extract(cid: str, who: str) -> dict:
    """在后台进程里提炼一次（不占这一轮的延迟）。

    生产用这个：chat 的 p95 已经 3 秒，再叠 1.5 秒提炼就 4.5 秒了（12-01 实测）。
    沙盒里用 `extract.run` 内联，好当场看见结果。
    """
    path = os.path.join(V2, "memory", "extract.py")
    try:
        subprocess.Popen([sys.executable, path, "--cid", str(cid), "--qq", str(who)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return {"spawned": True}
    except Exception as exc:  # noqa: BLE001
        return {"spawned": False, "error": f"{type(exc).__name__}: {exc}"}


def _persona() -> str:
    try:
        return open(PERSONA, encoding="utf-8").read().strip()
    except OSError:
        return ""


# ---------------- 场 / 提炼（后台跑）----------------

_EXTRACT_BUSY: set = set()
_EXTRACT_GUARD = threading.Lock()


def _extract_bg(cid: str, who: str, extract) -> None:
    """后台提炼。

    以前是同步调（注释写着"单开进程，不占这一轮的延迟"，v2 里根本不是）：
    一次几十秒全算在她这一轮——12-05 17:12 那轮总 75.7s，其中 38.3s 是它在跑。
    """
    with _EXTRACT_GUARD:
        if cid in _EXTRACT_BUSY:
            return
        _EXTRACT_BUSY.add(cid)
    try:
        extract(cid, who)
    except Exception:  # noqa: BLE001
        pass
    finally:
        with _EXTRACT_GUARD:
            _EXTRACT_BUSY.discard(cid)


# ---------------- 回忆工具（12-06）----------------

RECALL_K = 3        # 一条查询取回几条：她自己点的，宁少不滥
RECALL_LINES = 5    # 摆进出口最多几行


def _midnight(now: float, away: int = 0) -> int:
    lt = time.localtime(now - away * 86400)
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))


_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_int(text):
    """‘五’/‘二十五’/‘30’ → int；认不出返回 None。"""
    t = str(text or "").strip().replace("分", "").strip()
    if t.isdigit():
        return int(t)
    if t in _CN_DIGIT:
        return _CN_DIGIT[t]
    if "十" in t:
        a, b = t.split("十", 1)
        if a and a not in _CN_DIGIT:
            return None
        tens = _CN_DIGIT.get(a, 1) if a else 1
        if b and b not in _CN_DIGIT:
            return None
        ones = _CN_DIGIT.get(b, 0) if b else 0
        return tens * 10 + ones
    return None


def _day_shift(q: str) -> int:
    if "前天" in q:
        return 2
    if re.search(r"昨晚|昨天|昨夜", q):
        return 1
    if "后天" in q:
        return -2
    if re.search(r"明天|明早", q):
        return -1
    return 0


def _clock_window(q: str, now: float):
    """钟点 → 那一小时 [HH:00, HH+1:00) 的窗口；认不出就 None。

    先认带年月的完整时间（2026-12-18 17:30），再认 17:30 / 5:30 /
    下午五点半 / 五点半。没有上午下午的 1–12 点按她现在所在半天补；
    带昨天/明天就跟着挪日期。只取钟点附近那一小时，不扩大成整天。
    """
    m = re.search(
        r"(?<!\d)(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*[日号]?"
        r"(?:[T\s]+(\d{1,2})[:：](\d{1,2}))?", q)
    if m:
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if m.group(4) is not None:
                h = int(m.group(4))
                start = int(time.mktime((y, mo, d, h, 0, 0, 0, 0, -1)))
                return start, start + 3600, m.group(0)
            start = int(time.mktime((y, mo, d, 0, 0, 0, 0, 0, -1)))
            return start, start + 86400, m.group(0)
        except (ValueError, OverflowError):
            pass

    period = ""
    m = re.search(r"(?<!\d)(\d{1,2})[:：](\d{2})(?!\d)", q)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
    else:
        m = re.search(
            r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)?\s*"
            r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,2})\s*[点时]\s*"
            r"(半|一刻|三刻|[0-9]{1,2}\s*分?|[零〇一二两三四五六七八九十]{1,2}\s*分?)",
            q)
        if not m:
            return None
        period, htxt, mtxt = m.group(1) or "", m.group(2), m.group(3)
        h = _cn_int(htxt)
        mi = (30 if mtxt == "半" else 15 if mtxt == "一刻" else
              45 if mtxt == "三刻" else _cn_int(mtxt))
    if h is None or mi is None or h < 0 or h > 23 or mi < 0 or mi > 59:
        return None
    if any(p in period for p in ("下午", "傍晚", "晚上")) and h < 12:
        h += 12
    elif period == "中午" and h <= 3:
        h += 12
    elif period == "凌晨" and h == 12:
        h = 0
    elif not period and h < 12 and time.localtime(now).tm_hour >= 12:
        h += 12
    if h > 23:
        return None
    base = time.localtime(now - _day_shift(q) * 86400)
    start = int(time.mktime((base.tm_year, base.tm_mon, base.tm_mday, h, 0, 0, 0, 0, -1)))
    return start, start + 3600, m.group(0)


def _time_window(query: str, now: float | None = None) -> tuple:
    """她查询里的时间词 → (since, until, 词)。认不出就不限。

    时间是她唯一一定会写对的锚（"昨晚"比"那句话"实）。先按窗口把候选压下来，
    再在里面算相关——顺序反了，537 条里同话题的永远排在前面。
    "昨晚"按昨天 18:00 到今早 6:00：凌晨说的"昨晚"就是刚过去的这一夜。
    """
    q = str(query or "")
    now = time.time() if now is None else now
    clock = _clock_window(q, now)
    if clock:
        return clock
    today = _midnight(now)
    m = re.search(r"(\d{1,2})\s*[-月/]\s*(\d{1,2})", q)
    if m:
        try:
            year = time.localtime(now).tm_year
            start = int(time.mktime((year, int(m.group(1)), int(m.group(2)),
                                     0, 0, 0, 0, 0, -1)))
            if start <= now + 86400:
                return start, start + 86400, m.group(0)
        except Exception:  # noqa: BLE001
            pass
    if "前天" in q:
        return _midnight(now, 2), _midnight(now, 1), "前天"
    if re.search(r"昨天|昨晚|昨夜", q):
        if re.search(r"晚|夜", q):
            return _midnight(now, 1) + 18 * 3600, today + 6 * 3600, "昨晚"
        return _midnight(now, 1), today, "昨天"
    # 一天里的时段（12-13 补）：她最常用的就是"今早""上午"，以前这几个词一个都不认，
    # 于是窗口落空、整库检索——今天 8 次查询里 5 次 win 是空的，翻不到就是这么来的。
    if re.search(r"今早|早上|早晨|上午", q):
        return today, today + 12 * 3600, "今早"
    if re.search(r"中午", q):
        return today + 11 * 3600, today + 14 * 3600, "中午"
    if re.search(r"下午", q):
        return today + 12 * 3600, today + 18 * 3600, "下午"
    if re.search(r"傍晚", q):
        return today + 17 * 3600, today + 21 * 3600, "傍晚"
    if re.search(r"今晚", q):
        return today + 18 * 3600, None, "今晚"
    if re.search(r"明天", q):
        return today + 86400, today + 2 * 86400, "明天"
    if re.search(r"今天", q):
        return today, None, "今天"
    if re.search(r"刚才|刚刚", q):
        return int(now - 2 * 3600), None, "刚才"
    if re.search(r"那天|上次|上回|之前|以前|那次", q):
        return int(now - 30 * 86400), None, "上次"
    return None, None, ""


# 翻过的不重复给（12-06，`#537` 第 4 条）：她 13:10 / 13:13 / 13:29 连翻同一条，
# 同一段内容三轮都进了【刚想起来的】。20 分钟内同一条不再注入；
# 但"翻到了"照样记账（`found`），否则会被当成"翻不到"写成想不起来。
RECALL_DEDUP_S = 1200
RECALL_STATE = os.path.join(V2, "state", "recall_recent.json")
# 她查询里的指代词（12-13）：有这个、又解析出时间窗时，改走"按窗口取原话"，
# 因为她要的是"那段时间我们说过什么"，不是拿"那句"去撞字。
RE_POINTER = re.compile(r"那句|这句|那个|这个|那件|这件|那次|刚才说的|刚刚说的")
RECALL_WINDOW_K = 6      # 按窗口取时给多条：一个人自己认，比程序猜她指哪句准


def _recall_recent(cid: str) -> dict:
    """这个会话 20 分钟内给过的 id → 时间。读不到就当空。"""
    try:
        with open(RECALL_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    now = time.time()
    out = {}
    for key, at in (data.get(cid) or {}).items():
        try:
            at = float(at)
        except (TypeError, ValueError):
            continue
        if now - at < RECALL_DEDUP_S:
            out[str(key)] = at
    return out


def _recall_remember(cid: str, ids: list) -> None:
    """记下这一轮真给了的 id；顺手把过期的清掉。写失败不影响这一轮。"""
    if not ids:
        return
    try:
        with open(RECALL_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    now = time.time()
    for key in list(data):
        kept = {}
        for k, at in (data[key] or {}).items():
            try:
                if now - float(at) < RECALL_DEDUP_S:
                    kept[str(k)] = float(at)
            except (TypeError, ValueError):
                continue
        if kept:
            data[key] = kept
        else:
            data.pop(key, None)
    cur = data.setdefault(cid, {})
    for mid in ids:
        cur[str(mid)] = now
    try:
        os.makedirs(os.path.dirname(RECALL_STATE), exist_ok=True)
        tmp = RECALL_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, RECALL_STATE)
    except OSError:
        pass


def _recalled_ids(surface_items: list, book) -> list[str]:
    """这一轮真递到她眼前的 id：浮现 + 回忆册。去重，顺序不重要。"""
    out, seen = [], set()
    for it in surface_items or []:
        mid = str((it or {}).get("id") or "")
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    if book is not None:
        for mid in book.node_ids():
            if mid and mid not in seen:
                seen.add(mid)
                out.append(mid)
    return out


# ---------------- 回忆两拍（12-15，#605）----------------
# 找：只给"有这么一场"，放进回忆册；翻：她要细节才回原话。
# 记忆兜底：没有场可落时（梦、独立事件）直接给一条摘要，不假装是场。

_NOT_FOUND = "（记不清了，好像没有关于这个的记忆。）"


def _recall_client(mem):
    """回忆的查询可能带向量，要自己的 25 秒超时（12-13 的教训：10 秒会掐掉）。"""
    if type(mem).__name__ == "MemorydClient":
        try:
            return expect._client(timeout=RECALL_TIMEOUT)
        except Exception:  # noqa: BLE001
            return mem
    return mem


def _recall_fallback(mem, cid, query, book, state, recent, since=None, until=None,
                     remember=True):
    if mem is None:
        return _NOT_FOUND
    mem = _recall_client(mem)
    try:
        got = mem.call("recall", query=query, k=RECALL_K, since=since, until=until,
                       vector=True) or {}
    except Exception as exc:  # noqa: BLE001
        state["err"] = type(exc).__name__
        got = {}
    kept = []
    for it in (got or {}).get("items") or []:
        body = " ".join(str(it.get("judgment") or "").split())
        if not body:
            continue
        mid = str(it.get("id") or "")
        if mid and mid in recent:
            continue
        if mid and mid in state.setdefault("mem", set()):
            continue
        kept.append(it)
        if len(kept) >= 2:
            break
    if not kept:
        return _NOT_FOUND
    ids = []
    for it in kept:
        book.add_memory(it, origin=situation._origin_tag(it, cid))
        mid = str(it.get("id") or "")
        if mid:
            ids.append(mid)
            state["mem"].add(mid)
    if cid and ids and remember:
        _recall_remember(cid, ids)
    return book.render()


def _agreement_items(mem, cid, who, since, until, book, state, remember=True):
    """第一拍的另一半：这个钟点附近、还挂着的约定/期望。

    只查这个人的未落地账（existing expect_list），按 expect_at 落在查询那一小时间
    筛；找到就进回忆册，第二拍再翻原话。没有就照旧去落场。
    """
    if mem is None or not str(who or "").strip() or not since:
        return False
    try:
        got = mem.call("expect_list", user_qq=str(who), limit=20) or {}
    except Exception as exc:  # noqa: BLE001
        state["err"] = type(exc).__name__
        return False
    lo = int(since)
    hi = int(until) if until else None
    seen = state.setdefault("concerns", set())
    cand = []
    for it in (got.get("items") or []):
        mid = str(it.get("id") or "")
        due = int(it.get("expect_at") or it.get("created_at") or 0)
        if not mid or not due or mid in seen:
            continue
        if due < lo or (hi is not None and due >= hi):
            continue
        cand.append((abs(due - lo), it))
    if not cand:
        return False
    cand.sort(key=lambda x: (x[0], int(x[1].get("expect_at") or 0)))
    ids = []
    for _, it in cand[:2]:
        book.add_concern(it)
        state["concerns"].add(str(it.get("id")))
        ids.append(str(it.get("id")))
    if cid and ids and remember:
        _recall_remember(cid, ids)
    return True


def _recall_find(mem, cid, query, book, state, now=None, remember=True, who: str = ""):
    """第一拍：先只想起有哪一场/哪件约定。"""
    query = " ".join(str(query or "").split())
    if not query:
        return _NOT_FOUND
    since, until, word = _time_window(query, now)
    content = " ".join(query.replace(word, " ").split()).strip() if word else query
    recent = _recall_recent(cid) if cid else {}
    if not since:
        # 主跳是时间或人：没有时间锚就不硬猜是哪一场，按旧路找记忆（梦里的事也在那儿）
        return _recall_fallback(mem, cid, query, book, state, recent, remember=remember)
    if _agreement_items(mem, cid, who, since, until, book, state, remember=remember):
        return book.render()
    excluded = set(state.setdefault("gone", set()))
    excluded |= {str(k)[6:] for k in recent if str(k).startswith("scene:")}
    ranked = locate.rank_scenes(content, cid, since=since, until=until, now=now,
                                exclude=excluded, limit=20)
    has_content = bool(locate._qgrams(content))
    scene = None
    if ranked:
        if has_content:
            good = [r for r in ranked if float(r.get("_rel") or 0) > 0]
            scene = good[0] if good else None
        else:
            scene = ranked[0]
    if scene is not None:
        # 本轮淘汰的候选（没选中的那几场）这轮不再捞
        for r in ranked:
            if str(r.get("id")) != str(scene.get("id")):
                state["gone"].add(str(r.get("id")))
        row = locate.scene_row(scene)
        scene_item = book.add_scene(scene, row)
        if who:
            try:
                note = closure_mod.find(
                    mem, f"{scene.get('summary') or ''} {content}".strip(),
                    who=who, after=int(scene.get("end_at") or 0),
                )
                if note:
                    scene_item["closed_note"] = note
            except Exception:  # noqa: BLE001  了结找不到不影响旧场回忆
                pass
        if cid and remember:
            _recall_remember(cid, [row["id"]])
        state.setdefault("scenes", set()).add(str(scene.get("id")))
        return book.render()
    return _recall_fallback(mem, cid, query, book, state, recent, since=since, until=until,
                            remember=remember)


def _recall_detail(mem, cid, query, book, state, now=None, remember=True, who: str = ""):
    """第二拍：她要那一场的细节，才把原话带顺序拿出来。"""
    query = " ".join(str(query or "").split())
    scene = book.last_scene()
    if scene is None:
        concern = book.last_concern()
        if concern is not None:
            detail = str(concern.get("reasoning") or "").strip()
            return book.render() + (f"\n（当时原话：{detail[:200]}）" if detail else "")
        if book.items:
            return book.render() + "\n（只记得这些了，细节想不起来了。）"
        out = _recall_find(mem, cid, query, book, state, now=now,
                           remember=remember, who=who)
        scene = book.last_scene()
        if scene is None:
            return out
    quotes = []
    raw_ids = []
    start, end = int(scene.get("start_at") or 0), int(scene.get("end_at") or 0)
    if mem is not None:
        mem = _recall_client(mem)
    if mem is not None and cid and start and end:
        rows = []
        try:
            if query:
                rg = mem.call("raw_search", cid=cid, query=query,
                              since=start, until=end, k=6, by_time=False) or {}
                rows = list((rg or {}).get("items") or [])
            if not rows:
                rg = mem.call("raw_search", cid=cid, query=query or "",
                              since=start, until=end, k=6, by_time=True) or {}
                rows = list((rg or {}).get("items") or [])
        except Exception as exc:  # noqa: BLE001
            state["err"] = type(exc).__name__
            rows = []
        rows.sort(key=lambda it: int(it.get("created_at") or 0))
        recent = _recall_recent(cid)
        for it in rows:
            rid = str(it.get("id") or "")
            if rid and rid in recent:
                continue
            role = str(it.get("role") or "user")
            who = "我" if role == "bot" else (str(it.get("name") or "").strip() or "他")
            body = " ".join(str(it.get("judgment") or "").split())
            if not body:
                continue
            quotes.append({"who": who, "text": body, "at": it.get("created_at") or 0})
            if rid:
                raw_ids.append(rid)
        if raw_ids and remember:
            _recall_remember(cid, raw_ids)
    book.add_detail(scene["key"], quotes, feeling=scene.get("feeling") or "")
    state.setdefault("details", []).append(scene["key"])
    if not quotes:
        return book.render() + "\n（只记得有这么一场，细节想不起来了。）"
    return book.render()


# ---------------- 一轮 ----------------

def _grams(s: str) -> set:
    t = "".join(str(s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)}


# 12-20：自己的约定/打算才以「我」开头；「我等他…」仍是等他的账（15:41 现场踩到）。
_WAIT_ANCHOR_RE = re.compile(
    r"^我(?:还|在|正|一直|就|没|没有|还没)*"
    r"(?:等(?:着|待)?(?:他|她|你|TA|ta|用户|对方|回来)|"
    r"等到(?:他|她|你|TA|ta|用户|对方|回来)?|"
    r"见(?:到|着)?(?:他|她|你|TA|ta|用户|对方))")


def _is_own_anchor(anchor: str) -> bool:
    a = str(anchor or "").strip()
    return a.startswith("我") and not _WAIT_ANCHOR_RE.match(a)


_SPOKEN_WAIT_RE = re.compile(
    r"(?:等你|等他|等她|等用户|等TA|等ta|等回来|等(?:着|到|一会儿|一下)|门口等|在门口等)"
)
_SPOKEN_PROMISE_RE = re.compile(r"我(?:答应|保证|说定了)")


def _spoken_anchor(said: str) -> str:
    """她这一轮真说出口的等待/承诺，取那一句当开账候选（12-20）。"""
    for raw in (said or "").split("\n"):
        line = " ".join(str(raw or "").split())
        line = re.sub(r"^[（(][^）)]*[）)]\s*", "", line).strip()
        if _SPOKEN_WAIT_RE.search(line) or _SPOKEN_PROMISE_RE.search(line):
            return line[:30]
    return ""


def _decision_text(tags: dict, open_acct: dict | None) -> str:
    """说侧要照着的已定决定（只传决定，不传 felt 数值/判词）。"""
    loop = str((tags or {}).get("loop") or "").strip().lower()
    if not open_acct or loop not in SETTLE_OUTCOMES:
        return ""
    text = " ".join(str(open_acct.get("text") or "").split())[:60]
    if loop == "given_up":
        return ("「" + text + "」这事这一轮判了放下；"
                "别再当成还没了结的事追问，嘴上软硬自己定。")
    if loop == "missed":
        return "「" + text + "」到这会儿没动静，这一轮判了没等到。"
    return "「" + text + "」这事这一轮了结了（settled）。"




def _account_supported(anchor: str, flag: dict, rows: list, his_text: str,
                       recent: list | None = None, said: str = "") -> bool:
    """这笔账有没有底。没有就不开（12-06）。

    12-06 14:18-14:37：她说"昨天你只回我一个嗯"，翻了两轮什么都没有，然后编了个
    "三月七号 晚上十一点四十"，最后把这句写成了账去逼问。账一旦落库，下一轮就挂进
    【我在等】，越追越真——所以宁可这一轮不挂，也不能挂一笔空的。

    有底 =
      · 自己的约定/打算（锚点以「我」开头）：她刚说过的对话里（含本轮出口的话）有同样的字
      · 等他的账（其他锚点）：**他**这句话里有同样的字
      · 或者这一轮真翻回来的记忆/原话里有（梦不算）
    没翻过（flag 为空）不据此拦——不能因为"没查"就判她编。
    """
    a = str(anchor or "").strip()
    if not a:
        return False
    g = _grams(a)
    if _is_own_anchor(a):
        # 12-20：自己的约定不是「他欠的」——依据从最近对话（她/他都算）来。
        # 本轮她才出口的那句 `said` 也要算，否则新计划要等下一轮才认得。
        basis = " ".join([str(r.get("text") or "") for r in (recent or [])]
                         + [str(said or "")])
        if g & _grams(basis) or g & _grams(his_text):
            return True
    elif g & _grams(his_text):
        return True
    # 12-11：以前"没翻过就放行"，于是 11:37 那笔「那半句到底想说什么」凭空挂上——
    # 他那句是「嗯嗯～（摸摸阿岚的胸）」，一个字都对不上。现在必须有出处：
    # 他的原话里、或者这一轮真翻回来的记忆/原话里。
    for r in rows or []:
        # 梦不算他说过的话（12-16）：梦里他答应的事，不能给她的账当出处。
        if str(r.get("type") or "") == "梦":
            continue
        # 只看**翻回来的那段话本身**有没有这笔账的字。
        # 光"翻到他一句原话"不算：12-06 那句原话是他否认（"你都还没出生啊"）。
        if g & _grams(r.get("judgment")):
            return True
    return False


def _recent_his(recent: list | None, fallback: str = "", limit: int = 120) -> str:
    """最近几句他说的原话，凑到不超过 limit 字（新的在后）；开账时给账带走。

    不用新字段：值还是塞进既有 `his`；`store.expect_open` 会再截一次。
    """
    parts: list[str] = []
    for r in reversed(recent or []):
        if str(r.get("role") or "") != "user":
            continue
        t = " ".join(str(r.get("text") or "").split())
        if not t:
            continue
        if len(" ".join(parts + [t])) > limit:
            break
        parts.insert(0, t)
    s = " ".join(parts)
    if not s:
        s = " ".join(str(fallback or "").split())[-limit:]
    return s[-limit:]

def _mentions(anchor: str, said: str) -> bool:
    """她说出口的这几条里，有没有提到这事的那一点。

    锚点只有八到十二个字，所以先整串比，再退到二字组（过一半就算提了）。
    """
    a = "".join(str(anchor or "").split()).rstrip("。").strip('"“”')
    said = "".join(str(said or "").split())
    if len(a) < 2 or not said:
        return False
    if a in said:
        return True
    grams = {a[i:i + 2] for i in range(len(a) - 1)}
    if not grams:
        return False
    hits = sum(1 for g in grams if g in said)
    return hits * 2 >= len(grams)


def run(cid: str, who: str, text: str, *, caller, chat=None, at=None, mem=None,
        value=None, dry: bool = True,
        extract=None, name: str = "", group: bool = False, dream=None,
        opening: bool = False) -> dict:
    """跑一轮。

    caller  —— 收场摘要/提炼之类的直连调用（`caller(kind, prompt) -> str`）
    chat    —— 两通道的工具对话接口（必给）
    mem     —— 记忆客户端（默认 `expect._client()`）；测试里传假的
    dry     —— True 时**不写任何库**（raw_add/账/心情/收场 episode 都不落），只算和返回
    value   —— 实验用：固定心情值（不给就用 `state/mood.json` 的真实累积）
    extract —— 提炼的入口（`extract.run` 的薄包装，默认不跑）；测试里传假的
    dream   —— 梦里的主线原话：[{"role": "user"/"bot", "text": ...}, …]。
               给了就是做梦（`dream/`）：原话不入库、梦话不落 raw、不开不结账、
               不动好感；**心情照常写**（梦里受的惊是真的，`#452`）。
    opening —— 她主动起话头（12-02）：没有"他那句话"，所以原话不落库、处境不放【刚才】，
               换成【上一次说话】+ 联想一件旧事；账照读、照挂。
    """
    if chat is None:
        raise ValueError("合思一轮需要 chat（老链路已删）")
    in_dream = dream is not None
    t0 = time.time()
    out = {"say": [], "messages": [], "emoji": [], "silent": False,
           "expect": "", "name": "", "fen": "", "flags": {},
           "charges": {}, "ms": {}, "fatal": None, "cid": cid, "who": who}
    mem = mem or expect._client()

    # ① 原话入库（拿 id，才能知道本场主线到哪儿了）。做梦不写 raw：
    #    写了下一轮的主线就分不清梦和真事，她真会以为他说过（`#452`）。
    his_id = None
    if not dry and not in_dream and not opening:
        try:
            his_id = (mem.call("raw_add", cid=cid, qq=str(who), role="user",
                               text=str(text)[:2000], name=str(name or "")) or {}).get("id")
        except Exception as exc:  # noqa: BLE001
            out["flags"]["raw_add_failed"] = f"{type(exc).__name__}"

    # ② 拼一次处境（两个调用共用）；账只取一次，好在 ⑤ 里结算。
    #    梦里没有账：账要么有证据才算，梦里他答应的话不是证据（`#452`）。
    t1 = time.time()
    his_ctx = ""
    if not in_dream and str(text or "").strip():
        # 只拿**他**说过的几句当线索：她自己提过的词不能算，否则账又自己转起来（`#461`）
        try:
            rows = situation.read_recent(cid, 6, his_id)
            his_ctx = " ".join(str(r.get("text") or "") for r in rows
                               if r.get("role") == "user")
        except Exception:  # noqa: BLE001
            his_ctx = ""
    # 挂过一天的账先结掉（`#545`）：不然它们永远 awaiting=1，新账还一笔笔往上叠。
    if not in_dream and not dry:
        try:
            _expired = expect.expire(who, client=mem)
            if _expired:
                out["flags"]["acct_expired"] = _expired
        except Exception:  # noqa: BLE001  账的事不许弄坏一轮
            pass
    dream_rows = None
    if in_dream:
        dream_rows = [{"id": i, "role": r.get("role") or "user", "text": r.get("text") or "",
                       "at": r.get("at") or 0, "name": r.get("name") or ""}
                      for i, r in enumerate(dream)]
    # 取记忆的查询：他这句；主动开口时拿最后那句
    query = str(text or "")
    if opening:
        try:
            tail = situation.read_recent(cid, 3)
            query = str((tail[-1] or {}).get("text") or "") if tail else ""
        except Exception:  # noqa: BLE001
            query = ""
    # 线索：给 person.encounter 去取记忆（不在这里调 mem）
    surface_cue = None
    if not in_dream and not dry:
        her_text = ""
        try:
            tail6 = situation.read_recent(cid, 6)
            for r in reversed(tail6):
                if r.get("role") == "bot" and str(r.get("text") or "").strip():
                    her_text = str(r.get("text") or "")
                    break
        except Exception:  # noqa: BLE001
            her_text = ""
        his_cue = str(text or "")
        if opening and not his_cue:
            try:
                tail1 = situation.read_recent(cid, 1)
                if tail1 and tail1[-1].get("role") == "user":
                    his_cue = str(tail1[-1].get("text") or "")
            except Exception:  # noqa: BLE001
                his_cue = ""
        try:
            recent_ids = list(_recall_recent(cid).keys()) if cid else []
        except Exception:  # noqa: BLE001
            recent_ids = []
        surface_cue = {"cid": cid, "who": who, "his": his_cue, "her": her_text,
                       "query": query, "opening": bool(opening),
                       "skip_ids": recent_ids, "limit": 3}
    enrich = not in_dream
    # 身体先动：他这句里带身体，就先涨一点（在"她想"之前）
    body_store = body.load(BODY_STATE)
    if not dry:
        body_store = body.save(body.touch(body_store, text))

    # 场：本场原话 = 主线 messages；上一场没收口就先收（场级 episode）；
    # 她在这个场里还没开口时，新场抬头带【上一场】。
    history_rows: list = []
    prev_rows: list = []
    history_msgs: list = []
    prev_text = ""
    if in_dream:
        try:
            history_msgs = scene_flow.to_messages(dream_rows or [], group=group)
        except Exception:  # noqa: BLE001
            history_msgs = []
    else:
        try:
            sp = scene_flow.parts(cid, before_id=his_id, now=time.time(), group=group)
            history_rows = sp.get("history") or []
            prev_rows = sp.get("prev") or []
        except Exception:  # noqa: BLE001  场读不到不许弄坏一轮
            history_rows, prev_rows = [], []
        if prev_rows and not dry and caller is not None:
            try:
                scene_flow.ensure_scene(cid, who, prev_rows, mem=mem,
                                        caller=caller, group=group)
            except Exception:  # noqa: BLE001
                pass
        try:
            history_msgs = scene_flow.to_messages(history_rows, group=group)
        except Exception:  # noqa: BLE001
            history_msgs = []
        has_bot = any(str(r.get("role") or "") == "bot" for r in history_rows)
        if prev_rows and not has_bot:
            try:
                prev_text = scene_flow.prev_block(cid, prev_rows, now=time.time())
            except Exception:  # noqa: BLE001
                prev_text = ""
    final_user = ""
    if not in_dream and not opening and str(text or "").strip():
        final_user = str(text).strip()
        if group and str(name or "").strip():
            final_user = f"{str(name).strip()}：{final_user}"
    out["flags"]["mainline"] = {
        "messages": len(history_msgs),
        "chars": sum(len(str(m.get("content") or "")) for m in history_msgs),
        "prev": bool(prev_text),
        "his": bool(final_user),
    }
    def _on_surface(items):
        """她的共享层取完记忆后，QQ 这边把这一轮的册子记上（别的场景不记）。"""
        if items and cid:
            try:
                _recall_remember(cid, [str(it.get("id")) for it in items if it.get("id")])
            except Exception:  # noqa: BLE001
                pass
        out["flags"]["surface"] = [
            {"id": it.get("id"), "kind": it.get("kind"), "state": it.get("state"),
             "why": it.get("why")} for it in items if it.get("id")]

    situ_think = ""
    # 当前挂着的那一笔（只读）：开账/关账都由潜意识判，说侧只看见"有这一笔"。
    open_acct = None
    if not dry and not in_dream:
        try:
            _opened0 = expect.open_items(who, 1)
            open_acct = _opened0[0] if _opened0 else None
        except Exception:  # noqa: BLE001
            open_acct = None

    # 这一轮开始时的心情存底（潜意识看它；说侧看这一轮 felt 落完后的投影）
    mood_store = load_mood()
    speak_state: dict = {}

    def _project_state(tags: dict) -> dict:
        """这一轮 felt 的状态结果先算成投影（不落盘）：给说侧看、说完按同一份存。

        与 persona.project_state 同一实现；说侧看「结果」（心情七档/身体/场景），
        不是 felt 原值/判词。
        """
        if speak_state:
            return speak_state
        ps = person.project_state(
            tags or {}, cid=cid, who=who, his_text=str(text), open_acct=open_acct,
            mood_store=mood_store, body_store=body_store, scene_data={})
        speak_state.update({"tags": dict(tags or {}), "shot": ps.get("shot"),
                            "self_settled": bool(ps.get("settled")),
                            "mirror": bool(ps.get("mirror")),
                            "mood": ps.get("mood"), "body": ps.get("body")})
        return speak_state

    # ③ 合思（12-15）：想 →（翻）→ felt → 说
    t2 = time.time()
    book = book_mod.Book()
    rstate = {"gone": set()}
    head = "【群里刚说的这些】" if group else "【对方刚发来的这句】"

    def _reach2(args: dict) -> str:
        rstate["calls"] = int(rstate.get("calls") or 0) + 1
        q = " ".join(str(x) for x in (args.get("when"), args.get("who"),
                                      args.get("what")) if x)
        try:
            remember = not dry and not in_dream
            if bool(args.get("detail")):
                return _recall_detail(mem, cid, q, book, rstate, remember=remember, who=who)
            return _recall_find(mem, cid, q, book, rstate, remember=remember, who=who)
        except Exception:  # noqa: BLE001
            return "（记不清了，好像没有关于这个的记忆。）"

    def _build_qq_prompt(items, _surface_text, channel="speak", tags=None):
        nonlocal situ_think
        tags = tags or {}
        acct = [open_acct] if open_acct else None
        group_note = situation.group_speaker_note(cid, who, name) if group else ""
        if channel == "appraise":
            # 唯一注入拼装：compose_round 按 MANIFEST 排块；这里只给数据。
            prompt = situation.compose_round(
                cid, who, "appraise",
                rules=[group_note, think.appraise_spec()],
                include_now=enrich, value=value,
                store=(None if value is not None else mood_store),
                body_store=body_store, scene_block="",
                profile_text=(situation.profile_block(cid, query, who=who) if enrich else ""),
                prev_text=prev_text, surface_items=items, account_items=acct,
                assoc_item=(situation.read_assoc(cid, who) if opening else None),
                group=group,
                peer_text="",
            )
            situ_think = prompt
            out["ms"]["situation"] = round((time.time() - t1) * 1000)
            return prompt
        # 意识：说前投影后的状态 + 挂账只读 + basis/unknown/已定；
        # 画像、浮现、回忆册、felt 工具记录不进；本场原话是前面的主线 messages。
        ps = _project_state(tags)
        prompt = situation.compose_round(
            cid, who, "speak",
            rules=[group_note, think.speak_spec(), gen.style(group=group, opening=opening)],
            include_now=enrich, value=value,
            store=(None if value is not None else ps["mood"]),
            body_store=ps["body"], scene_block="",
            mark_body=True,
            prev_text=prev_text,
            group=group,
            account_items=acct,
            account_note="（只给你心里有数，不一定要提）",
            basis_items=tags.get("basis") or [],
            unknown_items=tags.get("unknown") or [],
            decision_text=_decision_text(tags, open_acct),
            peer_text="",
        )
        out["ms"]["situation"] = round((time.time() - t1) * 1000)
        return prompt

    merged_result = person.encounter(
        cue=surface_cue, chat=chat, mem=mem, prompt_builder=_build_qq_prompt,
        history=history_msgs, final_user=final_user,
        basis_filter=(None if in_dream else
                      (lambda items: scene_flow.filter_basis(
                          items, history_rows, str(text or ""), group=group))),
        allow_recall=not in_dream, recall_fn=_reach2,
        # 门铃（#463）：只有真轮（不是梦、不是实验 dry）才给
        ring_fn=(ring_mod.press if ring_mod and not in_dream and not dry else None),
        ring_schema=(ring_mod.SCHEMA[0] if ring_mod else None),
        policy={"surface_write": True, "on_surface": _on_surface})
    tags_m = merged_result.get("tags") or dict(think.TAGS_DEFAULT)
    tags_m["recall"] = []
    out["flags"]["basis"] = tags_m.get("basis") or []
    out["flags"]["unknown"] = tags_m.get("unknown") or []
    parsed = {"name": tags_m.get("mood_tag") or "", "fen": "", "think": "",
              "tags": tags_m,
              "flags": {"channels": True, "steps": merged_result.get("steps"),
                        **(merged_result.get("flags") or {})}}
    out["ms"]["think"] = round((time.time() - t2) * 1000)
    out["flags"]["think"] = dict(parsed["flags"])
    if parsed["tags"].get("anchor_guess"):
        # 写成"他会不会/几点"了：那是预测，不是期望（A9 要数的比例）
        out["flags"]["think"]["anchor_guess"] = True
    if parsed["tags"].get("anchor_long"):
        out["flags"]["think"]["anchor_long"] = parsed["tags"]["anchor_long"]
    out["name"], out["fen"] = parsed["name"], parsed["fen"]
    recall_rows: list = []
    recall_flag: dict = {}
    recent_ctx: list = []
    if not dry and not in_dream and cid:
        try:
            recent_ctx = situation.read_recent(cid, 8)
        except Exception:  # noqa: BLE001
            recent_ctx = []

    # ④ 说话（合思已把话说完）：用 gen.parse 过一遍剥掉标签并把 say_stats 算回来
    t3 = time.time()
    speech = merged_result.get("say") or ""
    gp = gen.parse(speech, name=parsed["name"], fen="", group=group)
    if not in_dream:
        prev_said = ""
        for _m in reversed(history_msgs):
            if _m.get("role") == "assistant" and str(_m.get("content") or "").strip():
                prev_said = str(_m.get("content") or "")
                break
        if prev_said:
            _say2, _dropped = gen.drop_repeat_first(gp.get("say") or [], prev_said)
            if _dropped:
                gp["say"] = _say2
                gp["stats"] = gen.stats(_say2)
                gp["flags"]["repeat_first_dropped"] = True
                out["flags"]["repeat_first_dropped"] = 1
    pred = str(parsed["tags"].get("predict") or "").strip()
    g = {"say": gp["say"], "expect": pred,
         "flags": gp["flags"], "stats": gp["stats"]}
    out["ms"]["gen"] = round((time.time() - t3) * 1000)
    out["say"], out["expect"] = g["say"], g["expect"]
    out["flags"]["gen"] = g["flags"]
    out["flags"]["say_stats"] = g.get("stats") or {}   # 末条收口/长条（`#537` 验收）

    # 切分 + 清洗：她在生成里怎么断行，就发几条（一行 = 一条消息）
    committed = commit_mod.commit("\n".join(g["say"]))
    out["messages"] = committed["messages"]
    out["emoji"] = committed["emoji"]
    out["silent"] = committed["silent"]
    out["topic_end"] = bool(committed.get("topic_end"))   # 群里：说完这句可以散了
    out["flags"]["commit"] = committed["flags"]
    if book is not None and rstate and rstate.get("calls"):
        try:
            used = book.mark_used("\n".join(out.get("messages") or []))
            out["flags"]["recall_book"] = {
                "n": len(book.items), "used": used,
                "calls": int(rstate.get("calls") or 0),
                "details": len(rstate.get("details") or []),
            }
        except Exception:  # noqa: BLE001  记册子不许弄坏一轮
            pass
    # 被想起就记深（12-17）：这一轮真递给她看的（浮现 + 回忆册）在回复走完后回写强度
    if not dry and not in_dream and not ISO:
        try:
            _marks = _recalled_ids(out["flags"].get("surface") or [], book)
            if _marks:
                out["flags"]["reinforce"] = mem.call("reinforce", ids=_marks) or {}
        except Exception as exc:  # noqa: BLE001  强化失败不弄坏这一轮
            out["flags"]["reinforce_error"] = type(exc).__name__
    if not dry and not in_dream and not ISO and committed["messages"]:
        # 她的话也要落库：不然下一轮【刚才】里只有对方在自言自语（12-01 补）
        written = commit_mod.persist_bot(mem, cid, who, committed["messages"])
        if written != len(committed["messages"]):
            out["flags"]["bot_raw_failed"] = written

    # ⑤ 落账：心情 / 好感 / 账。说侧已经看过这一轮的投影；这里只把同一份存下来，
    # 不再 charge.pick / body.charge 第二遍。
    tags = parsed["tags"]
    outcome = str(tags.get("loop") or "").strip().lower()
    # 还挂着的未落地记忆在进 prompt 前取过了（open_acct）。
    if speak_state:
        _mirror = bool(speak_state.get("mirror"))
        shot = speak_state.get("shot")
        store = speak_state.get("mood") or load_mood()
        if shot:
            out["charges"]["mood"] = shot
        if not dry and shot:
            save_mood(mood.prune(store))
    else:
        # 潜意识没记下来 / 没走到说侧：按老路结算
        try:
            _mirror = bool(situation.mirror_block(who).strip())
        except Exception:  # noqa: BLE001
            _mirror = False
        shot = charge.pick(tags, bool(open_acct) and outcome in SETTLE_OUTCOMES,
                           mirror=_mirror,
                           # 账里存的"这事多重"，不是这一轮的 impact（那被结果污染了）
                           acct_impact=int((open_acct or {}).get("impact") or 0))
        store = load_mood()
        if shot:
            out["charges"]["mood"] = shot
            if not dry:
                mood.add(store, shot[0], shot[1])
                save_mood(mood.prune(store))
    out["charges"]["mood_line"] = (mood.render(value) if value is not None
                                   else mood.line(store))

    if not dry and not in_dream:
        out["charges"]["bond"] = bond.on_net(who, tags.get("net"), tags.get("impact"))

    # 身体：这一轮的净好坏/多重（`设计-身体-2026-12-05.md`）。数值只在 out.charges.body/
    # 日志；V2_BODY=1 只决定处境里出不出现 body.render() 的人话块。
    if speak_state:
        body_store = speak_state.get("body") or body_store
        if not dry:
            body_store = body.save(body_store)
    elif not dry:
        body_store = body.save(body.charge(body_store, tags.get("net"),
                                           tags.get("impact"), his_text=text))
    out["charges"]["body"] = body.brief(body_store)

    # 镜像**这一轮不写**（`#444`）：它是慢变量，按单条消息挪会把"我猜他怎么看我来衡量"
    # 变成"他答我的成功率"，还把账的预测那一栏的原料借来用。改成每天回顾记忆时整句重写，
    # 见工作单"做梦系统"。平时只读、只注入。


    acct_result = {}
    closure_to_write = None
    said_turn = "\n".join(out.get("messages") or [])
    gave_up_said = bool(RE_GIVEUP.search(said_turn))
    if gave_up_said:
        out["flags"]["gave_up_said"] = True   # 只记观察；账由下一轮 appraise 判
    anchor_tag = str(tags.get("anchor") or "").strip()
    own_anchor = _is_own_anchor(anchor_tag)
    # 账**影子也写**（12-04）：它是她自己的状态，落在影子自己的库里，跟生产一个字都不通；
    # 反过来挡住它，影子里的账就只有 12-01 那条老底，注入门永远空转——
    # 12-03 那天"窗帘 0 次"不是门赢了，是门后面根本没有账（`#472`）。
    if not dry and not in_dream:
        if open_acct and outcome in SETTLE_OUTCOMES:
            acct_result = expect.close(
                open_acct["id"], outcome, surprise=str(tags.get("surprise") or ""),
                # missed 是他"没动静"，不是他这句说了什么——别把他无关的那句当结局写进去
                actual="" if outcome == "missed" else str(text)[:120],
                cid=cid, qq=str(who), impact=int(tags.get("impact") or 0), client=mem)
            if acct_result.get("closed"):
                out["flags"]["settle"] = {"id": open_acct["id"], "outcome": outcome}
                closure_to_write = (
                    str(tags.get("anchor") or open_acct.get("text") or "").strip(),
                    outcome, "close",
                )
        elif (not group) and (not opening) and outcome not in SETTLE_OUTCOMES:
            # 12-20：开账候选只有两个来源——
            #   ① 潜意识 anchor（他的账要 predict，自己的约定不用）；
            #   ② 她这轮真说出口的等待/承诺（appraise 没填锚点时兜底）。
            # 说出口的话不再另写一条账：开/关账都由这里这一处判。
            cand = ""
            cand_own = False
            if anchor_tag and (out["expect"] or own_anchor):
                cand, cand_own = anchor_tag, own_anchor
            else:
                sp = _spoken_anchor(said_turn)
                if sp:
                    cand = sp
                    cand_own = _is_own_anchor(sp)
                    out["flags"]["anchor_from_said"] = sp[:20]
            if cand and open_acct:
                # 已经挂着一笔：**不再开新账**（规格 §3 只有一件）。
                out["flags"]["acct_held"] = True
            elif cand and (out["expect"] or cand_own):
                if not _account_supported(cand, recall_flag, recall_rows,
                                          str(text), recent_ctx, said=said_turn):
                    # 她自己都没翻到、他也没说过：这一笔不挂（12-06 那个"嗯"）
                    out["flags"]["anchor_unsupported"] = cand[:20]
                else:
                    # 新挂一笔：期望来自 think，预测来自生成（两栏分开写，`#381`）
                    # when/impact（12-12）：他猜他什么时候有动静、这件事多重——都在这边定
                    # 结算时再给就已经被结果污染了。12-20：自己的约定（锚点「我」开头）
                    # 由 store 落成 type=任务，可以没有预测；他的账仍是期望。
                    acct_result = expect.open_(who, cand,
                                               out["expect"], cid=cid, client=mem,
                                               anchor=cand,
                                               his=_recent_his(recent_ctx, str(text)),
                                               when=str(tags.get("when") or ""),
                                               impact=int(tags.get("impact") or 0))
    out["charges"]["account"] = acct_result

    # 12-20 单一写者：她说出口的话不再直接关账。她这轮说了“不问了/忘了就忘了”，
    # 等下一轮 appraise 在【刚才】里看到后填 loop=given_up；loop 空就先挂着。
    if (not dry) and (not in_dream) and (not ISO) and closure_to_write is None \
            and not open_acct:
        anchor_now = str(tags.get("anchor") or "").strip()
        if anchor_now and outcome in SETTLE_OUTCOMES:
            closure_to_write = (anchor_now, outcome, "loop_no_account")

    if closure_to_write and (not dry) and (not in_dream) and (not ISO):
        anchor_w, outcome_w, why = closure_to_write
        if anchor_w:
            try:
                _cr = closure_mod.record(mem, cid, who, anchor_w, outcome_w)
                if _cr and not _cr.get("error"):
                    out["flags"]["closure"] = {
                        "id": str(_cr.get("id") or ""), "outcome": outcome_w,
                        "why": why, "anchor": anchor_w[:20],
                    }
                elif isinstance(_cr, dict) and _cr.get("error"):
                    out["flags"]["closure_error"] = str(_cr.get("error"))[:80]
            except Exception as exc:  # noqa: BLE001  了结记不住不弄坏这一轮
                out["flags"]["closure_error"] = type(exc).__name__

    # 提炼：攒够 3 条新对话才动手。**后台跑**——以前同步调，一次几十秒全算在她这一轮
    # （12-05 17:12 那轮总 75.7s，其中 38.3s 是它在跑）。
    if not dry and not ISO and extract is not None:      # extract 必须是可调用（不给就不提炼）
        threading.Thread(target=_extract_bg, args=(cid, who, extract), daemon=True).start()
        out["flags"]["extract_bg"] = True
    out["ms"]["total"] = round((time.time() - t0) * 1000)
    return out
