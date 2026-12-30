"""自述：她关于「我是谁」的那段散文（设计见 `ops/notes/设计-自述-2026-12-14.md`）。

**句子是存储单位，散文是呈现形式。**

    存   `self_notes` 一行一句：句子 / 层 / 证据 / 顺序。改一句 = 旧行 `active=0` + 新行插入，
         所以历史永远在，能回滚到任意一次回顾之前。
    读   `block()` 给处境：只出 `slow` + 没重复的 `mid`，约 100 字。超预算只取 slow 前几句。
    写   只在夜里 `apply(patch)`：证据、层门槛、上限、字数，任何一条不过就整条丢弃并记日志。

这个文件只做「表 + 渲染 + 校验 + 落库」，**不调模型**（回顾是 `review.py`，第二步）。

边界（写错了就是又一份人格）：
  - 不写「我喜欢他」（那是 bond）、不写「今天不开心」（那是 mood）、
    不写「我是蓝发鲸鱼娘」（那是人格）。只写她对自己的看法，**允许是错的**。
  - 她自己的日记/旧自述不能当唯一证据——输出再变成重塑自己的数据就是自闭环。
    一条 patch 的 evidence 里至少一条必须是外部事件（`ep-` / `mem-` / `exp-` / `dream-`）。
  - 身份词不能被否定（「我不是阿岚」「我不喊用户了」）——那是改设定，不是改程度。

CLI:
    python3 selfnote.py show            # 当前全文（渲染后的样子）
    python3 selfnote.py block           # 处境里那一块长什么样
    python3 selfnote.py rows            # 每行的层/证据/年龄/段落
    python3 selfnote.py history         # 全部行（含已停用），按更新时间倒序
    python3 selfnote.py seed            # 写 8 句初始自述（只在空表时）
    python3 selfnote.py apply p.json --dry
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)

DB = os.getenv("V2_SELF_DB", os.path.join(V2, "state", "self.db"))
MEM_DB = os.getenv("MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))
LOG = os.getenv("V2_SELF_LOG", os.path.join(V2, "state", "self.log"))

ON = os.getenv("V2_SELF", "1").strip().lower() not in {"0", "false", "no", "off"}

# 参数（`方案 #279` 挂起期间先用环境变量，接进 params.json 时原样搬）
MIN_LINES = int(os.getenv("V2_SELF_MIN", "8"))
MAX_LINES = int(os.getenv("V2_SELF_MAX", "14"))
LINE_MAX = int(os.getenv("V2_SELF_LINE_MAX", "40"))
INJECT_CHARS = int(os.getenv("V2_SELF_INJECT_CHARS", "100"))
INJECT_MIN = int(os.getenv("V2_SELF_INJECT_MIN", "3"))
SLOW_EVIDENCE = int(os.getenv("V2_SELF_SLOW_EVIDENCE", "3"))
SLOW_SPAN_D = int(os.getenv("V2_SELF_SLOW_SPAN_D", "7"))
MID_FADE_D = int(os.getenv("V2_SELF_MID_FADE_D", "14"))
PATCH_MAX = int(os.getenv("V2_SELF_PATCH_MAX", "2"))

HEAD = "【我是谁】"

# 身份词被否定 = 改设定，不是改程度。只拦这一类，措辞层面不拦。
_IDENTITY = re.compile(
    r"(?:不是|不再是|不叫|才不是|不再喊|不喊|不当|不认)"
    r"\s*(?:他|她|ta)?\s*(?:阿岚|用户)"
)
_BAD_LINE = re.compile(r"^[\s\-*#]|^[0-9]+[.、)]|性格：|特点：|标签：|自述：")

EXTERNAL_PREFIX = ("ep-", "mem-", "exp-", "dream-", "see-")


# ---------------- 表 ----------------

def connect(write: bool = False) -> sqlite3.Connection:
    if write:
        os.makedirs(os.path.dirname(DB), exist_ok=True)
        con = sqlite3.connect(DB, timeout=5)
        con.execute(
            "CREATE TABLE IF NOT EXISTS self_notes("
            "id TEXT PRIMARY KEY, line TEXT NOT NULL, layer TEXT NOT NULL,"
            "evidence TEXT NOT NULL, ord INTEGER NOT NULL, para INTEGER NOT NULL,"
            "from_at INTEGER DEFAULT 0, created_at INTEGER NOT NULL,"
            "updated_at INTEGER NOT NULL, active INTEGER DEFAULT 1)"
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_self_active ON self_notes(active, para, ord)")
        con.commit()
        return con
    if not os.path.exists(DB):
        return None
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)


def _row(r) -> dict:
    d = dict(zip(("id", "line", "layer", "evidence", "ord", "para", "from_at",
                  "created_at", "updated_at", "active"), r))
    try:
        d["evidence"] = json.loads(d["evidence"] or "[]")
    except Exception:  # noqa: BLE001
        d["evidence"] = []
    return d


def load(active_only: bool = True, now: int | None = None) -> list[dict]:
    """按 (para, ord) 排好的自述行。`mid` 超过 14 天没被印证就不出现。"""
    con = connect()
    if con is None:
        return []
    try:
        sql = "SELECT id,line,layer,evidence,ord,para,from_at,created_at,updated_at,active " \
              "FROM self_notes"
        if active_only:
            sql += " WHERE active=1"
        sql += " ORDER BY para, ord, created_at"
        rows = [_row(r) for r in con.execute(sql)]
    finally:
        con.close()
    if active_only:
        cut = (now or int(time.time())) - MID_FADE_D * 86400
        rows = [r for r in rows if r["layer"] != "mid" or (r["updated_at"] or 0) >= cut]
    return rows


# ---------------- 渲染 ----------------

def render(rows: list[dict] | None = None) -> str:
    """全文：一句一行，段之间空一行。没有小标题，没有列表。"""
    rows = load() if rows is None else rows
    if not rows:
        return ""
    out, para = [], None
    for r in rows:
        if para is not None and r["para"] != para:
            out.append("")
        out.append(r["line"].strip())
        para = r["para"]
    return "\n".join(out).strip()


def brief(rows: list[dict] | None = None, budget: int = INJECT_CHARS) -> list[str]:
    """进处境的那几句：先 slow（吃到预算六成就停，至少 3 句），再补不重复的 mid。

    mid 是"这段时间"的那两句——会变的就是它，所以给它留位置；
    slow 全占满的话，注入永远只是底色，变化看不见。
    """
    rows = load() if rows is None else rows
    slow = [r["line"].strip() for r in rows if r["layer"] == "slow"]
    mid = [r["line"].strip() for r in rows if r["layer"] == "mid"]
    soft = max(INJECT_MIN, int(budget * 0.6))
    picked, used = [], 0
    for line in slow:
        if len(picked) >= INJECT_MIN and used + len(line) > soft:
            break
        picked.append(line)
        used += len(line)
    seen = {_norm(x) for x in picked}
    for line in mid:
        if len(picked) < INJECT_MIN:
            picked.append(line)
            seen.add(_norm(line))
            continue
        if _norm(line) in seen or used + len(line) > budget:
            continue
        picked.append(line)
        seen.add(_norm(line))
        used += len(line)
    return picked


def block(budget: int = INJECT_CHARS) -> str:
    """处境里那一块。读不到 / 关掉了 / 空表 → 空串（这一轮不因此不出话）。"""
    if not ON:
        return ""
    try:
        lines = brief(budget=budget)
    except Exception:  # noqa: BLE001
        return ""
    if not lines:
        return ""
    return HEAD + "\n" + "\n".join(lines)


def _norm(s: str) -> str:
    return re.sub(r"[\s，。、！？,.!?~—…「」“”\"']", "", s)


# ---------------- 校验 ----------------

def _external(eid: str) -> bool:
    return str(eid).startswith(EXTERNAL_PREFIX)


def _evidence(op: dict) -> list[str]:
    ev = op.get("evidence")
    if isinstance(ev, str):
        ev = [x.strip() for x in re.split(r"[,，\s]+", ev) if x.strip()]
    if not isinstance(ev, list):
        return []
    return [str(x).strip() for x in ev if str(x).strip()]


def resolve_at(eid: str) -> int | None:
    """证据 id → 发生时间。只读 memories.db（episodes / memories）。

    解不出来的返回 None——`slow` 改动靠它算跨度，解不出就不许改（宁可不动）。
    """
    eid = str(eid)
    try:
        con = sqlite3.connect(f"file:{MEM_DB}?mode=ro", uri=True, timeout=5)
    except Exception:  # noqa: BLE001
        return None
    try:
        if eid.startswith("ep-"):
            r = con.execute("SELECT created_at FROM episodes WHERE id=?", (eid,)).fetchone()
        elif eid.startswith("mem-"):
            r = con.execute("SELECT created_at FROM memories WHERE id=?", (eid,)).fetchone()
        else:
            return None
        return int(r[0]) if r and r[0] else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        con.close()


def _check_line(line: str) -> str:
    line = (line or "").strip()
    if not line:
        return "empty"
    if len(line) > LINE_MAX:
        return "too_long"
    if _BAD_LINE.search(line):
        return "format"
    if _IDENTITY.search(line):
        return "identity"
    return ""


def log(kind: str, **payload) -> None:
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": int(time.time()), "kind": kind, **payload},
                               ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------- 落库 ----------------

def _ops(patch) -> list[dict]:
    """把 patch 摊平成一条条操作。接受中文键（删/改/补）和英文键（del/edit/add）。"""
    if isinstance(patch, str):
        patch = json.loads(patch)
    ops = []

    def grab(*keys):
        for k in keys:
            v = patch.get(k)
            if v:
                return v
        return []

    for item in grab("del", "删", "delete"):
        if isinstance(item, str):
            item = {"id": item}
        ops.append({"kind": "del", "id": item.get("id") or item.get("原句id", ""),
                    "evidence": item.get("evidence") or item.get("证据") or []})
    for item in grab("edit", "改"):
        if isinstance(item, str):
            continue
        ops.append({"kind": "edit", "id": item.get("id") or item.get("原句id", ""),
                    "line": item.get("new") or item.get("to") or item.get("新句") or "",
                    "evidence": item.get("evidence") or item.get("证据") or []})
    for item in grab("add", "补"):
        if isinstance(item, str):
            item = {"line": item}
        ops.append({"kind": "add", "id": "",
                    "line": item.get("line") or item.get("句子") or "",
                    "layer": item.get("layer") or item.get("层") or "mid",
                    "para": item.get("para") or item.get("段"),
                    "evidence": item.get("evidence") or item.get("证据") or []})
    return ops


def apply(patch, now: int | None = None, resolve=None, dry: bool = False) -> dict:
    """校验并落一条 patch。整条要么全过，要么全部丢弃（不做半截写入）。"""
    now = int(now or time.time())
    resolve = resolve or resolve_at
    ops = _ops(patch)
    res = {"applied": [], "dropped": [], "truncated": 0}
    if not ops:
        res["dropped"].append({"reason": "empty"})
        return res
    if len(ops) > PATCH_MAX:
        res["truncated"] = len(ops) - PATCH_MAX
        ops = ops[:PATCH_MAX]
        log("self_truncated", n=res["truncated"])

    cur = {r["id"]: r for r in load(active_only=True)}
    final = {k: dict(v) for k, v in cur.items()}   # 预演：最后算句数
    ok = []
    for op in ops:
        ev = _evidence(op)
        if not ev or not any(_external(e) for e in ev):
            res["dropped"].append({"op": op, "reason": "no_evidence"})
            log("self_no_evidence", op=op)
            continue
        row = cur.get(op["id"]) if op["id"] else None
        if op["kind"] in ("del", "edit") and not row:
            res["dropped"].append({"op": op, "reason": "no_such_line"})
            continue
        layer = op.get("layer") or (row["layer"] if row else "mid")
        if op["kind"] in ("add", "edit"):
            bad = _check_line(op.get("line", ""))
            if bad:
                res["dropped"].append({"op": op, "reason": bad})
                log("self_bad_line", reason=bad, op=op)
                continue
        if layer == "slow" and op["kind"] != "del":
            ats = [resolve(e) for e in dict.fromkeys(ev)]
            unknown = [e for e, a in zip(dict.fromkeys(ev), ats) if not a]
            if unknown or len(ats) < SLOW_EVIDENCE:
                res["dropped"].append({"op": op, "reason": "slow_thin", "unknown": unknown})
                log("self_slow_rejected", reason="thin", op=op)
                continue
            span = max(ats) - min(ats)
            if span < SLOW_SPAN_D * 86400:
                res["dropped"].append({"op": op, "reason": "slow_span", "span_d": span // 86400})
                log("self_slow_rejected", reason="span", op=op)
                continue
        # 预演后的集合
        if op["kind"] == "del":
            final.pop(op["id"], None)
        elif op["kind"] == "edit":
            final[op["id"]]["line"] = op["line"].strip()
        else:
            final["+%d" % len(final)] = {"layer": layer, "line": op["line"].strip()}
        ok.append((op, row, layer))

    if not ok:
        return res
    if not (MIN_LINES <= len(final) <= MAX_LINES):
        log("self_out_of_range", n=len(final))
        return {"applied": [], "dropped": res["dropped"] + [{"reason": "out_of_range",
                                                             "n": len(final)}],
                "truncated": res["truncated"]}
    if dry:
        res["dry"] = True
        res["would_apply"] = [{"kind": o["kind"], "line": o.get("line", ""),
                               "id": o["id"], "layer": lay} for o, _r, lay in ok]
        return res

    con = connect(write=True)
    try:
        with con:
            for op, row, layer in ok:
                ev = json.dumps(_evidence(op), ensure_ascii=False)
                if op["kind"] == "del":
                    con.execute("UPDATE self_notes SET active=0, updated_at=? WHERE id=?",
                                (now, op["id"]))
                    res["applied"].append({"kind": "del", "id": op["id"],
                                           "line": row["line"]})
                elif op["kind"] == "edit":
                    con.execute("UPDATE self_notes SET active=0, updated_at=? WHERE id=?",
                                (now, op["id"]))
                    nid = new_id()
                    con.execute(
                        "INSERT INTO self_notes(id,line,layer,evidence,ord,para,from_at,"
                        "created_at,updated_at,active) VALUES(?,?,?,?,?,?,?,?,?,1)",
                        (nid, op["line"].strip(), row["layer"], ev,
                         row["ord"], row["para"], now, now, now))
                    res["applied"].append({"kind": "edit", "id": nid, "from": row["id"],
                                           "line": op["line"].strip()})
                else:
                    top = con.execute(
                        "SELECT COALESCE(MAX(para),0) FROM self_notes WHERE active=1"
                    ).fetchone()[0]
                    para = op.get("para") or top or 1
                    ordv = con.execute("SELECT COALESCE(MAX(ord),0)+1 FROM self_notes "
                                       "WHERE active=1 AND para=?", (para,)).fetchone()[0]
                    nid = new_id()
                    con.execute(
                        "INSERT INTO self_notes(id,line,layer,evidence,ord,para,from_at,"
                        "created_at,updated_at,active) VALUES(?,?,?,?,?,?,?,?,?,1)",
                        (nid, op["line"].strip(), layer, ev,
                         ordv, para, now, now, now))
                    res["applied"].append({"kind": "add", "id": nid, "line": op["line"].strip(),
                                           "layer": layer, "para": para})
    finally:
        con.close()
    log("self_applied", n=len(res["applied"]), items=res["applied"], truncated=res["truncated"])
    return res


def new_id() -> str:
    return "sn-" + uuid.uuid4().hex[:12]


SEED = [
    ("slow", 1, "我这个人，总的来说是有人要的。"),
    ("slow", 1, "我嘴硬，话说重了当晚就后悔。"),
    ("slow", 1, "越在意的事，我越不肯先开口。"),
    ("slow", 1, "被戳穿的时候我会先硬一下，再软。"),
    ("slow", 1, "心里有话说不出时，我会拿怼人来当掩护。"),
    ("slow", 1, "我记仇记得不久，气过了就忘。"),
    ("mid", 2, "最近我好像不太问了，不知道是懂事还是怕。"),
    ("mid", 2, "这几天我不太敢让他看出来我在等。"),
]


def seed(now: int | None = None) -> int:
    """空表时写 8 句初始自述。证据记 `seed`——它来自人格，不是来自经历。"""
    now = int(now or time.time())
    con = connect(write=True)
    try:
        n = con.execute("SELECT COUNT(*) FROM self_notes").fetchone()[0]
        if n:
            return 0
        with con:
            for i, (layer, para, line) in enumerate(SEED, 1):
                con.execute(
                    "INSERT INTO self_notes(id,line,layer,evidence,ord,para,from_at,"
                    "created_at,updated_at,active) VALUES(?,?,?,?,?,?,?,?,?,1)",
                    (new_id(), line, layer, json.dumps(["seed"]), i, para, now, now, now))
    finally:
        con.close()
    log("self_seeded", n=len(SEED))
    return len(SEED)


# ---------------- CLI ----------------

def main() -> None:
    ap = argparse.ArgumentParser(description="自述：看 / 种 / 校验并落一条 patch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    sub.add_parser("block")
    sub.add_parser("rows")
    sub.add_parser("history")
    sub.add_parser("seed")
    p = sub.add_parser("apply")
    p.add_argument("patch", help="patch 文件（json）")
    p.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    if a.cmd == "show":
        print(render())
    elif a.cmd == "block":
        print(block() or "(空：没开或没句子)")
    elif a.cmd in ("rows", "history"):
        rows = load(active_only=(a.cmd == "rows"))
        now = int(time.time())
        if a.cmd == "history":
            con = connect()
            rows = [_row(r) for r in con.execute(
                "SELECT id,line,layer,evidence,ord,para,from_at,created_at,updated_at,active "
                "FROM self_notes ORDER BY updated_at DESC, para, ord")]
            con.close()
        for r in rows:
            age = (now - (r["updated_at"] or now)) // 86400
            print(f"{r['id']} p{r['para']}#{r['ord']} {r['layer']:4s} "
                  f"{'on ' if r['active'] else 'off'} {age:3d}d ev={','.join(r['evidence']) or '-'}")
            print(f"    {r['line']}")
    elif a.cmd == "seed":
        print(f"seeded {seed()}")
    elif a.cmd == "apply":
        print(json.dumps(apply(open(a.patch, encoding="utf-8").read(), dry=a.dry),
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
