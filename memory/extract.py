"""提炼（extract）：把攒着的对话变成记忆里的一件事 + 几条事实。

**为什么自己做**（12-01 定 1.b）：旧插件那套是把旧插件**当库加载**（`legacy/hostmem.py`），
新系统不借它的代码。提示词的骨架沿用旧版（那份是在真实数据上调出来的），
但输出换成 v2 自己的形状。

一次提炼要产两样：
  1. **几条 memories** —— 能脱离这段对话独立看懂的事实（事件/画像/知识/情感/任务）
  2. **几条实体摘要** —— 这段对话真正涉及到的人/概念，整段重写，不是追加

场级 episode 不在这里写：一场聊完（空档或下一次开口）由
`situation/scene_flow.py` 收口，一场写一条（source='场'）。

什么时候提炼：**攒够 3 条新对话（最多 12 条）**才动手；不够就什么都不做
（旧版 `_extract_task` 的规则，`entries = fresh[-12:]`、`len<3` 跳过）。
判断"新的"用 `raw_msgs.id`，不用时间戳——两句话可能落在同一秒。

用法（CLI，给 turn 之后异步叫）：
    python3 extract.py --cid 用户:FriendMessage:YOUR_OWNER_QQ [--qq YOUR_OWNER_QQ]
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import config  # noqa: E402
import hybrid  # noqa: E402

MIN_NEW = 3
MAX_NEW = 12
LINE_CHARS = 120
INTEREST_SKIP = True      # v2 还没有"兴趣"这一层（没有消费者），先不收
STATE = os.getenv("V2_EXTRACT_STATE", os.path.join(V2, "state", "extract.json"))
XLOG = os.getenv("V2_EXTRACT_LOG", os.path.join(V2, "state", "extract.log"))

TYPES = ("事件", "画像", "知识", "情感", "任务")
PROFILE_DIMS = ("用户别名", "事实属性", "技能树", "关系图谱", "活跃项目")

PROMPT_HEAD = """你是一个记忆提炼器。输入一段 QQ 聊天记录，输出 JSON。

现在是 {now}（星期{weekday}）。
说话人是 {who}；「我」是阿岚自己（AI），「对方」就是这位说话人。

【第一步 记对方，也记自己】
- 记对方的：稳定偏好、身份、经历、约定、关系、共同记忆
- 记我自己的，只记三类：我答应过的事、我表过的明确立场、我的稳定偏好；用「我」开头写
- 我自己的性格、能力、说话风格、一时情绪，不记
- 对方的事主语写具体号码（{who}），不用"对方""群友"这类模糊指代
- 我说的话不代表对方，别当成对方的偏好
- 次数/频率只能数对方的消息：「问两遍了」「总是」这种是她的话，不算证据；要写次数就在 src 里列出对应条数的对方消息，列不出来就不写次数
- 每条事实带 src：支撑它的对话消息 id（行首 # 后面的数字，可多条）。关于对方的事实（type=画像，或写他做过/说过什么），src 里至少要有一条对方的消息；只有你自己说过的话撑不起关于对方的事实，就写成"她说…"或者不记。
- 这段更正/推翻了【现有画像】里哪条，把那条 id 放进顶层 retire_ids；没有就空。
- **梦、转述、推测**：一律写成"她梦见/她说/她以为"，不写成对方做过。梦不是两个人共同经历的

【时间规则】
- 每行前面的 [日期 时间] 是那条消息的发送时间；记录里的"今天/明天/昨天/下周"
  一律按**那一行的时间**换算，不按"现在"算
- 知道具体时间就写时间（如"2026-11-02 15:00"），只知道时段就写时段
- 时段（早上/下午）按消息的发送时间写；对方口头说的时段和这行时间对不上时，只写日期不写时段
- 判断不出就写"约 2026-11-02"，不要瞎猜

【第二步 值不值得记】命中任何一条就不记：
1. 对话里找不到依据的
2. 临时状态（一时情绪、单次口误、一次性操作）
3. 低价值噪音（寒暄、玩梗复读、发表情、"在吗"）
4. 高敏信息（密码、身份证、密钥、token）
5. 对别人的贬损评价或性格揣测
没有值得记的就给空数组，不要硬凑。

【第三步 每条事实怎么写】
- 每条只讲一件事，结论要能脱离这段对话独立看懂
- 只写具体事实：做了什么、要什么、约定了什么、经历了什么
- 对方的事主语写具体号码（{who}）；我自己的事用「我」，开头就写我答应过/我明确说过/我偏好什么
- 不推测心理，不写"有一定了解"这类空话
- 每条不超过 40 字；最多 3 条

【第四步 实体摘要】
对这段对话真正涉及的人/概念，各写一段 80-150 字的摘要，**整段重写**（融合旧摘要和新事实），
不是追加句子。没有新信息就省略。

【输出格式】只输出 JSON，不要解释、不要代码块：
{{"memories":[{{"type":"事件","judgment":"<号码> <日期> <发生了什么>",
   "src":[<消息id>],"reasoning":"<原话依据>","tags":["<标签>"],"entities":["person:<号码>"]}}],
 "retire_ids":[],
 "entity_updates":[{{"entity":"person:<号码>","summary":"…"}}]}}
type 只能是：事件 / 画像 / 知识 / 情感 / 任务。画像类的 tags 必须带一个维度词（{dims}）。
"""

_JSON_RE = re.compile(r"\{.*\}", re.S)
DIMS = "、".join(PROFILE_DIMS)


# ---------------- 读 ----------------

def _connect_ro():
    con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, STATE)


def pending_raw(cid: str, since_id: int = 0, limit: int = MAX_NEW) -> list:
    """这个会话里比 `since_id` 新的原话（按时间正序，最多 limit 条）。"""
    try:
        con = _connect_ro()
        try:
            rows = list(con.execute(
                "SELECT id, role, qq, text, at FROM raw_msgs WHERE cid=? AND id>? "
                "ORDER BY id ASC LIMIT ?", (str(cid), int(since_id), int(limit))))
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def max_id(cid: str) -> int:
    try:
        con = _connect_ro()
        try:
            row = con.execute("SELECT COALESCE(MAX(id),0) FROM raw_msgs WHERE cid=?",
                              (str(cid),)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0)


def render(rows: list) -> str:
    """对话 → 一段文本。她的行标「我」，对方的行标「对方」。"""
    out = []
    for r in rows:
        text = " ".join(str(r.get("text") or "").split())[:LINE_CHARS]
        if not text:
            continue
        who = "我" if str(r.get("role")) == "bot" else "对方"
        at = int(r.get("at") or 0)
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else "时间不明"
        # 12-16：行首带消息时间。之前只给「现在」，extract 把 12-15 19:15 说的
        # 「明天」按 12-16 的现在换算成了 12-17（e2c027 那笔）。
        out.append(f"[#{r.get('id')} {stamp}] {who}：{text}")
    return "\n".join(out)


# ---------------- 解析 ----------------

def parse(text: str) -> dict:
    """扒出那个 JSON。永不抛异常。"""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    m = _JSON_RE.search(raw)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _clip(s, n):
    return str(s or "").strip()[:n]


# ---------------- 落库 ----------------

def _scope_for(cid: str) -> str:
    """会话 → 记忆来源域（private:<qq> / group:<群号>），和检索侧同一套。"""
    return hybrid.scope_of(str(cid or "")) or "private"


def _norm_entity(eid: str) -> str:
    """模型写 `person:<号>`，库里节点 id 是 `ent:person:<号>`。"""
    eid = _clip(eid, 80)
    if eid.startswith(("person:", "group:", "concept:")):
        return "ent:" + eid
    return eid


def _profile_rows(who: str, limit: int = 20) -> list:
    """active 画像（只读）。给提示词列出现有画像，也用来校验 retire_ids。"""
    try:
        con = _connect_ro()
        try:
            rows = con.execute(
                "SELECT id, judgment FROM memories WHERE user_qq=? AND type='画像' "
                "AND active=1 ORDER BY created_at DESC LIMIT ?",
                (str(who), int(limit)),
            ).fetchall()
            return [{"id": str(r[0]), "judgment": str(r[1] or "")} for r in rows]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def _profile_ctx(who: str) -> str:
    rows = _profile_rows(who)
    lines = ["", "【现有画像】（这段更正/推翻了哪条，把 id 放进 retire_ids；没有就空）"]
    if not rows:
        lines.append("  （无）")
    for r in rows:
        lines.append(f"  [{r['id']}] {r['judgment'][:120]}")
    return "\n".join(lines)


_NUM_CN = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_RE_COUNT = re.compile(r"(?<![0-9零一二两三四五六七八九十百])"
                       r"([0-9]+|[零一二两三四五六七八九十百]+)\s*(?:次|遍|回|趟)")
_RE_FREQ = re.compile(r"(总是|每次|老是|一直|反复|连着|接连)")
_RE_FREQ_STRONG = re.compile(r"(总是|每次|老是|一直|反复)")


def _cn_int(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s in _NUM_CN:
        return _NUM_CN[s]
    if "百" in s:
        a, rest = s.split("百", 1)
        return (_NUM_CN.get(a, 1) if a else 1) * 100 + (_cn_int(rest) if rest else 0)
    if "十" in s:
        a, b = s.split("十", 1)
        return (_NUM_CN.get(a, 1) if a else 1) * 10 + (_NUM_CN.get(b, 0) if b else 0)
    return 0


def _repetition_need(text: str) -> int:
    """话里声称的次数/频率：需要几条不同的对方消息才撑得起（0=没有这类说法）。"""
    need = 0
    for m in _RE_COUNT.finditer(text or ""):
        need = max(need, _cn_int(m.group(1)))
    if _RE_FREQ.search(text or ""):
        need = max(need, 3 if _RE_FREQ_STRONG.search(text or "") else 2)
    return need


def _src_ok(it: dict, text: str, type_: str, who: str, roles: dict) -> bool:
    """关于对方的事实必须有对方的消息撑腰；她自己的话撑不起他的画像/事件。

    12-24：次数/频率（「问了两遍」「总是」）也要数对方的消息——src 里对方的
    消息条数不够声称的次数就拒，避免把她的一句「问两遍了」写成他的画像。
    """
    ents = {_norm_entity(x) for x in (it.get("entities") or []) if str(x).strip()}
    about_him = (type_ == "画像" or f"ent:person:{who}" in ents
                 or text.startswith(str(who)) or text.startswith("他"))
    if not about_him:
        return True
    src = it.get("src")
    if not isinstance(src, list):
        return False
    user_src = {str(x) for x in src if str(x) in roles and roles[str(x)] == "user"}
    if not user_src:
        return False
    need = _repetition_need(text)
    if need > 1 and len(user_src) < need:
        return False
    return True


def _write_memories(mem, cid, who, items, rows=None) -> tuple:
    """最多落 3 条**有效的**：类型不对/来源不过的跳过，不占名额。顺手把实体边连上。

    12-20：关于他的事实必须有一条他的消息作 src（bot 自己说的不算）；被拒的返回计数，
    不静默吞。
    """
    ids = []
    links = []
    rejected = []
    scope = _scope_for(cid)
    roles = {str(r.get("id")): str(r.get("role") or "") for r in (rows or [])}
    for it in (items or []):
        if len(ids) >= 3:
            break
        text = _clip(it.get("judgment"), 120)
        type_ = str(it.get("type") or "事件").strip()
        if not text or type_ not in TYPES:
            continue
        if rows is not None and not _src_ok(it, text, type_, who, roles):
            rejected.append(text[:40])
            continue
        try:
            r = mem.call("remember", text=text, type=type_,
                         scope=scope, user_qq=str(who),
                         tags=",".join(it.get("tags") or []))
            mid = str((r or {}).get("id") or "")
            ids.append(mid)
            ents = [_norm_entity(x) for x in (it.get("entities") or []) if str(x).strip()]
            if mid and ents:
                links.append({"mem_id": mid, "entities": ents})
        except Exception:  # noqa: BLE001  一条失败不该拖垮整次提炼
            continue
    if links:
        try:
            mem.call("mem_link", links=links)
        except Exception:  # noqa: BLE001  记忆已落，连边失败不重写
            pass
    return ids, rejected


def _write_entities(mem, items) -> int:
    n = 0
    for it in (items or [])[:5]:
        eid = _norm_entity(it.get("entity") or "")
        summary = _clip(it.get("summary"), 600)
        if not eid or not summary:
            continue
        parts = eid.split(":", 2)
        kind, name = (parts[1], parts[2]) if len(parts) == 3 and parts[0] == "ent" else ("", "")
        try:
            if kind and name:
                # upsert：老人物更新摘要、不存在的新人先建节点（以前只用 entity_set，0 行命中）
                mem.call("entity_upsert", eid=eid, kind=kind, name=name, summary=summary)
            else:
                mem.call("entity_set", id=eid, summary=summary)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def _xlog(rec: dict) -> None:
    """来源拦下的/停用的画像落一行日志，别静默吞（12-20）。"""
    try:
        with open(XLOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------- 一轮提炼 ----------------

def run(cid: str, caller, mem, who: str = "", state: dict = None,
        save: bool = True, now: float = None) -> dict:
    """够 3 条就提炼一次。返回 {"skipped"|"memories"|"entities"|"error"}（不写 episode）。"""
    state = load_state() if state is None else state
    if cid in state:
        since = int((state[cid] or {}).get("last_id") or 0)
    else:
        # 第一次见这个会话：**从最近的 12 条开始**，不从 2000 条历史的第一条啃起
        since = max(0, max_id(cid) - MAX_NEW)
    rows = pending_raw(cid, since)
    if len(rows) < MIN_NEW:
        return {"skipped": f"只有 {len(rows)} 条新对话（要 {MIN_NEW} 条）", "new": len(rows)}

    transcript = render(rows)
    if len(transcript) < 20:
        return {"skipped": "对话太短", "new": len(rows)}

    t = time.localtime() if now is None else time.localtime(now)
    prompt = PROMPT_HEAD.format(
        now=time.strftime("%Y-%m-%d %H:%M", t),
        weekday="一二三四五六日"[t.tm_wday],
        who=str(who or "对方"),
        dims=DIMS,
    ) + "\n【这段对话】\n" + transcript

    prompt = prompt + _profile_ctx(who)
    raw = caller("extract", prompt) or ""
    data = parse(raw)
    if not data:
        return {"error": "模型没给出能解析的 JSON", "raw": raw[:400], "new": len(rows)}

    mem_ids, rejected = _write_memories(mem, cid, who, data.get("memories"), rows)
    n_ent = _write_entities(mem, data.get("entity_updates"))

    retire_ids = [str(x) for x in (data.get("retire_ids") or []) if str(x).strip()]
    valid_retire = []
    if retire_ids:
        known = {r["id"] for r in _profile_rows(who, limit=200)}
        valid_retire = [x for x in retire_ids if x in known][:5]
        if valid_retire:
            try:
                mem.call("mem_retire", ids=valid_retire)
            except Exception:  # noqa: BLE001  停用失败不该弄坏这次提炼
                valid_retire = []

    if rejected or valid_retire:
        _xlog({"at": int(time.time()), "cid": cid, "who": str(who),
               "rejected": rejected, "retired": valid_retire})
    if save:
        state[cid] = {"last_id": int(rows[-1]["id"]), "at": int(time.time())}
        save_state(state)

    out = {"memories": mem_ids, "entities": n_ent, "new": len(rows)}
    if rejected:
        out["rejected"] = rejected
    if valid_retire:
        out["retired"] = valid_retire
    return out

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cid", required=True)
    ap.add_argument("--qq", default="")
    args = ap.parse_args()

    sys.path.insert(0, os.path.join(V2, "turn"))
    from client import MemorydClient  # noqa: E402
    import direct  # noqa: E402

    who = args.qq or ""
    if not who and ":" in args.cid:
        tail = args.cid.rsplit(":", 1)[-1]
        who = tail if tail.isdigit() else ""
    out = run(args.cid, direct.caller, MemorydClient(), who=who)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
