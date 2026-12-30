"""场：一段连续对话的边界、主线 messages、收场摘要（场级 episode）、【上一场】。

场怎么切：同一个 cid 里，相邻两条原话的间隔超过阈值就算另一场。
    私信 > 1 小时（3600 秒）    群里 > 30 分钟（1800 秒）
只看时间，不按字数切。单次送进模型的原话超过 SAFE_CHARS（30,000 字）才在
传输层截最早的，并标一句“前面还有约 X 字没装下”——不切场、不影响收场摘要
归属哪一场。

收场：下一次开口时，上一场已经收口。把上一场 raw 全段压成一条场级 episode
（source='场'，第一人称，summary <= 150 字），写进 episodes 表。已经写过就不
再写；模型失败/解析不出就不写，下一轮再试，本轮不带【上一场】。
同一段原话只认一条（按 cid + start_at + end_at + turns 判重）。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if os.path.join(V2, "memory") not in sys.path:
    sys.path.insert(0, os.path.join(V2, "memory"))

import episode as episode_mod  # noqa: E402

DB = os.getenv("MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))

GAP_PRIVATE = 3600       # 私信：空档 > 1 小时
GAP_GROUP = 1800         # 群聊：空档 > 30 分钟
PREV_MAX_AGE_S = 7 * 24 * 3600   # 12-28：上一场只带 7 天内的；20 天前的群场不再当现在
SAFE_CHARS = 30000       # 单次送进模型的转录上限（传输层截断，不切场）
MIN_ROWS = 2             # 一条原话的场不写 episode
SOURCE = "场"
MARK = "【上一场】"
LINE_CHARS = 160         # 摘要进摘要提示/落库的长度
MOODS = "平静/开心/得意/担心/烦/委屈/别扭/失落/兴奋/说不上来"
BASIS_MAX = 3           # 与 think/felt.BASIS_MAX 同一上限
BASIS_WHAT = 80
BASIS_SOURCE = 200

PROMPT = """把下面这一场对话压成一条回忆，给自己看。用第一人称「我」，对方写「他」
（群里其他人写名字，别把不同的人混成一个「他」）。

只输出一个 JSON，不要解释、不要代码块：
{{"summary":"这一场是怎么回事：我、他、经过、结果；2 到 3 句，不超过 150 字",
 "feeling":"我这一场下来对自己或对方的新认识，一句，不超过 40 字，用「原来我…」或「原来对方…」开头",
 "mood_tag":"从这几个里挑一个：{moods}",
 "impact":2}}

impact 按这件事多久缓过来算 1-5：1 说完就过去 / 2 过一会儿就好 / 3 到睡前还想着 /
4 到第二天还挂心 / 5 好几天缓不过来。
只写记录里有的，不补；还没落地的等待/约定不写进这里（账本管）。

记录（这一场）：
{transcript}
"""


def gap_for(cid: str, group: bool = False) -> int:
    raw = str(cid or "")
    if group or "GroupMessage" in raw:
        return GAP_GROUP
    return GAP_PRIVATE


def _connect_ro(db: str | None = None) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db or DB}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def read_rows(cid: str, db: str | None = None) -> list[dict]:
    """这个 cid 的全部原话（正序）。量最大几千条，直接读。"""
    try:
        con = _connect_ro(db)
        try:
            rows = con.execute(
                "SELECT id, role, qq, text, at, COALESCE(name,'') AS name "
                "FROM raw_msgs WHERE cid=? ORDER BY id ASC", (str(cid),)
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def split_scenes(rows: list[dict], gap: int) -> list[list[dict]]:
    """按空档把原话切场（正序输入、正序输出）。"""
    scenes: list[list[dict]] = []
    cur: list[dict] = []
    for r in rows or []:
        at = int(r.get("at") or 0)
        prev = int(cur[-1].get("at") or 0) if cur else 0
        if cur and at and prev and at - prev > gap:
            scenes.append(cur)
            cur = []
        cur.append(r)
    if cur:
        scenes.append(cur)
    return scenes


def parts(cid: str, before_id=None, now: float | None = None,
          group: bool = False, db: str | None = None) -> dict:
    """当前场的历史、上一场、以及当前这条（如果已经入库）。

    返回 {"history": [...], "prev": [...], "current": row|None}：
      · history —— 本场已经说过的原话（不含当前这条）
      · prev    —— 紧挨着的上一场
      · current —— 当前这条（before_id 找到时）
    before_id 给了就按入库时间切；没给（主动开口/ dry）就按 now 和最后一条的空档切。
    """
    gap = gap_for(cid, group)
    rows = read_rows(cid, db)
    if before_id is not None:
        try:
            bid = int(before_id)
        except (TypeError, ValueError):
            bid = None
        if bid is not None:
            rows = [r for r in rows if int(r.get("id") or 0) <= bid]
            current = rows[-1] if rows and int(rows[-1].get("id") or 0) == bid else None
            scenes = split_scenes(rows, gap)
            if not scenes:
                return {"history": [], "prev": [], "current": current}
            last = scenes[-1]
            history = [r for r in last if bid is None or int(r.get("id") or 0) != bid] \
                if current is not None else list(last)
            prev = scenes[-2] if len(scenes) >= 2 else []
            return {"history": history, "prev": prev, "current": current}
    now = time.time() if now is None else float(now)
    scenes = split_scenes(rows, gap)
    if not scenes:
        return {"history": [], "prev": [], "current": None}
    last_at = int(scenes[-1][-1].get("at") or 0)
    if last_at and now - last_at > gap:
        return {"history": [], "prev": scenes[-1], "current": None}
    return {"history": list(scenes[-1]),
            "prev": scenes[-2] if len(scenes) >= 2 else [],
            "current": None}


def all_scenes(cid: str, group: bool = False, db: str | None = None) -> list[list[dict]]:
    return split_scenes(read_rows(cid, db), gap_for(cid, group))


def _speaker(r: dict, group: bool) -> str:
    if str(r.get("role") or "") == "bot":
        return "我"
    if group:
        return str(r.get("name") or "").strip() or "群友"
    return "他"


def _msg_rows(rows: list[dict], group: bool) -> list[dict]:
    out = []
    for r in rows or []:
        text = str(r.get("text") or "").strip()
        if not text:
            continue
        if str(r.get("role") or "") == "bot":
            out.append({"role": "assistant", "content": text})
        else:
            name = str(r.get("name") or "").strip() if group else ""
            out.append({"role": "user", "content": (f"{name}：" if name else "") + text})
    return out


def _cut_oldest(items: list[dict], safe_chars: int) -> tuple[list[dict], int]:
    """从旧的那头丢，直到总字数 <= safe_chars；返回 (留下的, 丢掉的字数)。"""
    if safe_chars <= 0:
        return items, 0
    total = sum(len(str(m.get("content") or "")) for m in items)
    if total <= safe_chars:
        return items, 0
    dropped = 0
    keep = list(items)
    while keep and total > safe_chars:
        m = keep.pop(0)
        dropped += len(str(m.get("content") or ""))
        total -= len(str(m.get("content") or ""))
    if not keep:
        keep = [items[-1]] if items else []
    return keep, dropped


def to_messages(rows: list[dict], group: bool = False,
                safe_chars: int = SAFE_CHARS) -> list[dict]:
    """本场原话 -> 主线 messages（他=user，我=assistant）。

    超过 safe_chars 时只送最近的，开头标一句前面还有多少字没装下。
    """
    msgs = _msg_rows(rows, group)
    keep, dropped = _cut_oldest(msgs, int(safe_chars))
    if dropped and keep:
        keep[0] = dict(keep[0])
        keep[0]["content"] = f"（前面还有约 {dropped} 字的原话没装下）\n" + str(keep[0].get("content") or "")
    return keep


def _norm_text(text) -> str:
    return " ".join(str(text or "").split())


def filter_basis(items, rows: list[dict], current_text: str = "",
                 group: bool = False) -> list:
    """证据门：只留他这边能落地的 source；她自己的原话/动作不充当事实；
    当前这句固定放第一条。

    判断只用本场已入库的 raw 和当前这句：
      · source 在他这边（当前这句或本场 user 消息）出现过 -> 留；
      · source 只在她这边（本场 bot 消息）出现过 -> 丢；
      · 两边都没有（画像、记忆、上一场，或模型自己转述）-> 留，交给别的层核。
    当前这句在 appraise 的 basis 里已有（或提到它的原话）就提到最前；没有就补一条。
    空 source 不丢；它不是“出处”，只是没写。
    """
    cur = _norm_text(current_text)
    his = _norm_text("\n".join(
        [str(current_text or "")] +
        [str(r.get("text") or "") for r in (rows or [])
         if str(r.get("role") or "") != "bot"]))
    her = _norm_text("\n".join(
        str(r.get("text") or "") for r in (rows or [])
        if str(r.get("role") or "") == "bot"))
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            out.append(it)
            continue
        source = _norm_text(it.get("source"))
        if source and source not in his and source in her:
            continue
        out.append(it)
    if not cur:
        return out[:BASIS_MAX]
    idx = None
    for j, it in enumerate(out):
        if not isinstance(it, dict):
            continue
        # 只认 source 正好是这句的原话；片段/旧转述不算“已有当前这句”。
        if _norm_text(it.get("source")) == cur:
            idx = j
            break
    if idx is not None:
        current = out.pop(idx)
    else:
        current = {"what": cur[:BASIS_WHAT], "source": cur[:BASIS_SOURCE]}
    out.insert(0, current)
    return out[:BASIS_MAX]


def transcript(rows: list[dict], group: bool = False,
               safe_chars: int = SAFE_CHARS) -> str:
    """给收场摘要看的原话文本（带时间；超上限同样截最早的并标明）。"""
    lines = []
    for r in rows or []:
        text = " ".join(str(r.get("text") or "").split())
        if not text:
            continue
        at = int(r.get("at") or 0)
        stamp = time.strftime("%m-%d %H:%M", time.localtime(at)) if at else "时间不明"
        lines.append(f"[{stamp}] {_speaker(r, group)}：{text}")
    if not lines:
        return ""
    total = sum(len(x) for x in lines)
    dropped = 0
    while lines and total > safe_chars:
        dropped += len(lines[0]) + 1
        total -= len(lines[0]) + 1
        lines.pop(0)
    if not lines and rows:
        lines = [f"[时间不明] {_speaker(rows[-1], group)}：{rows[-1].get('text') or ''}"]
    if dropped:
        lines.insert(0, f"（前面还有约 {dropped} 字没装下）")
    return "\n".join(lines)


def _parse(text: str) -> dict:
    s = str(text or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return {}
    try:
        data = json.loads(s[i:j + 1])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def summarize(rows: list[dict], *, caller, group: bool = False,
              safe_chars: int = SAFE_CHARS) -> dict:
    """把一场压成 {summary, feeling, mood_tag, impact}；失败返回 {}。"""
    body = transcript(rows, group, safe_chars)
    if not body or caller is None:
        return {}
    prompt = PROMPT.format(moods=MOODS, transcript=body)
    try:
        raw = caller("note", prompt)
    except Exception:  # noqa: BLE001
        return {}
    data = _parse(raw)
    summary = " ".join(str(data.get("summary") or "").split())[:LINE_CHARS]
    if not summary:
        return {}
    feeling = " ".join(str(data.get("feeling") or "").split())[:120]
    tag = str(data.get("mood_tag") or "").strip()[:12]
    try:
        impact = max(0, min(5, int(data.get("impact") or 2)))
    except (TypeError, ValueError):
        impact = 2
    return {"summary": summary, "feeling": feeling, "mood_tag": tag, "impact": impact}


def _span(rows: list[dict]) -> tuple[int, int, int]:
    start = int(rows[0].get("at") or 0) if rows else 0
    end = int(rows[-1].get("at") or 0) if rows else 0
    return start, end, len(rows or [])


def _scope(cid: str) -> str:
    try:
        import hybrid
        return hybrid.scope_of(str(cid)) or "private"
    except Exception:  # noqa: BLE001
        return "private"


def scene_exists(cid: str, rows: list[dict], db: str | None = None) -> bool:
    if not rows:
        return False
    start, end, turns = _span(rows)
    try:
        con = _connect_ro(db)
        try:
            row = con.execute(
                "SELECT 1 FROM episodes WHERE cid=? AND source=? AND start_at=? "
                "AND end_at=? AND turns=? LIMIT 1",
                (str(cid), SOURCE, start, end, turns)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return row is not None


def episode_fields(cid: str, who: str, rows: list[dict], data: dict) -> dict:
    """一场摘要 -> memoryd episode_open 的 fields（唯一写入口用它）。"""
    start, end, turns = _span(rows)
    return {
        "cid": str(cid),
        "qq": str(who or ""),
        "scope": _scope(cid),
        "start_at": start,
        "end_at": end,
        "turns": turns,
        "summary": str(data.get("summary") or "")[:200],
        "feeling": str(data.get("feeling") or "")[:120],
        "mood_tag": str(data.get("mood_tag") or "")[:12],
        "impact": int(data.get("impact") or 0),
        "created_at": end,
        "source": SOURCE,
    }


def ensure_scene(cid: str, who: str, rows: list[dict], *, mem, caller,
                 group: bool = False, db: str | None = None) -> str:
    """上一场还没收口就收：写成一条 source='场' 的 episode；成功返回 id，否则 ""。

    12-27：没有对方消息的场（只有她主动开口的独白）不写场级回忆——否则
    「他伸着手等我」这种她自己演出来的现在时会被收成事实，下一轮又当
    【上一场】接着演。
    """
    if not rows or len(rows) < MIN_ROWS:
        return ""
    if not any(str(r.get("role") or "") == "user" for r in rows):
        return ""
    if scene_exists(cid, rows, db):
        return "exists"
    if mem is None or caller is None:
        return ""
    data = summarize(rows, caller=caller, group=group)
    if not data:
        return ""
    fields = episode_fields(cid, who, rows, data)
    try:
        got = mem.call("episode_open", fields=fields) or {}
    except Exception:  # noqa: BLE001
        return ""
    return str((got or {}).get("id") or "")


def prev_block(cid: str, rows: list[dict], now: float | None = None,
               db: str | None = None) -> str:
    """紧挨着的上一场（按 start/end 精确对上）渲染成【上一场】；没有就空串。"""
    if not rows:
        return ""
    start, end, _turns = _span(rows)
    try:
        con = _connect_ro(db)
        try:
            row = con.execute(
                "SELECT start_at, end_at, turns, summary, mood_tag FROM episodes "
                "WHERE cid=? AND source=? AND start_at=? AND end_at=? "
                "ORDER BY end_at DESC LIMIT 1",
                (str(cid), SOURCE, start, end)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    if not row or not str(row["summary"] or "").strip():
        return ""
    now_ts = time.time() if now is None else float(now)
    end_at = int(row["end_at"] or 0)
    if end_at and now_ts - end_at > PREV_MAX_AGE_S:
        return ""
    when = episode_mod._when(row["start_at"], end_at or row["end_at"], now_ts)
    body = episode_mod._trim(row["summary"])
    tag = str(row["mood_tag"] or "").strip()
    if tag:
        body = body.rstrip("。") + f"。（那阵子{tag}）"
    return "\n".join([MARK, f"  {when} —— {body}"])
