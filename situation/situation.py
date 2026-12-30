"""处境拼装器：把「她此刻的处境」拼成一段字（两个通道的 prompt 都读）。

这一轮被拆成两半（12-19）：appraise（潜意识）和 speak（意识）各自读同一份
处境的投影。这里只做「读 + 拼」，不做任何模型调用。

块的顺序从里往外（`enrich` 才带的标 *）：

    *【现在】            日期（YYYY-MM-DD HH:MM）+ 星期
    【我是谁】           自述那几句（12-14，`self/selfnote.py`，只读；约 100 字）
    【我心里这会儿】     mood.line() 七档一句；到两端再补一句 ruler() 的标尺
    【我这里】           身体状态一两人话（`V2_BODY=1` 才出；数值不出门）
    【这会儿的样子】     scene.block 的场景句
    【我猜对方怎么看我】  夜里做梦整句重写的那一句；没写过就不出
    *【你了解的】         他的人/群摘要——稳定事实（`V2_INJECT=1`）
    【我想起来的】       本轮取记忆浮出的账/普通记忆（`surface_block`）
    【上一场】           紧挨着的上一场（场级 episode 摘要，`scene_flow.prev_block`）
    本场原话不在这段字里：由 `scene_flow.to_messages` 变成 role messages，作为这次
    调用的 messages 前缀（他=user / 我=assistant）；这里只拼“这一轮”的处境/依据。
    【我想起一件事】       associate 带出来的一件（默认关，理由见下）

**标尺不进对话**：`mood.ruler()` 那句话是给她判轻重用的，跟七档那句同块、只在两端出现（`#387`）。

联想默认关：11-29 实测两种种子（人像噪声、语义 top1 多条 no_seed），命中率低且杂，
硬拼进处境只会让实验量到别的东西；槽留着，`assoc=True` 才出。

用法：
    python3 situation.py --cid 用户:FriendMessage:YOUR_OWNER_QQ --who YOUR_OWNER_QQ --mood -0.32
"""
import argparse
import os
import re
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)                      # $HEART_ROOT/v2
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(V2, "dynamics"))  # expect / mood
sys.path.insert(0, os.path.join(V2, "self"))      # 自述（12-14）
if V2 not in sys.path:
    sys.path.insert(0, V2)

import body  # noqa: E402  身体那一句（12-05，数值不出门）
import scene  # noqa: E402  这会儿身上什么样（12-05，她自己写）
import mirror  # noqa: E402  镜像那一句（12-01 起整句读，`#444`）
import mood  # noqa: E402
import selfnote  # noqa: E402  自述：【我是谁】（12-14，只读）
import settings as v2settings  # noqa: E402

DB = os.getenv("MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))
OWNER_QQ = v2settings.owner_qq()
CLIENT_DIR = os.getenv("MEM_CLIENT_DIR", os.path.join(V2, "memory"))
# 身体那句话进不进处境（12-05）：要先跟提示词那一轮一起定，默认关
BODY_ON = os.getenv("V2_BODY", "0").strip().lower() in {"1", "true", "yes", "on"}
MOOD_STATE = os.getenv("V2_MOOD_STATE", os.path.join(V2, "state", "mood.json"))


def _load_mood():
    import json
    try:
        with open(MOOD_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

RECENT_LIMIT = 10        # read_recent 的默认条数（只给内部线索/账底用，不再进 prompt）
RECENT_CHARS = 900       # read_recent 的字数上限
RECENT_GAP = 1800        # read_recent 往回读时的空档上限
ASSOC_CHARS = 80


# ---------------- 读 ----------------

def _connect_ro():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def _trim_recent(rows: list) -> list:
    """从最近往回拿，撞到"另一场"或者字数预算就停。

    `rows` 是 DESC 的（最新在前），返回正序、能进【刚才】的那几条。
    两个上限：条数在 SQL 里就限了，这里管**字数**——热聊时 10 条能有 2000 字，
    材料一多，"这一句怎么接"就会被压掉（12-05 砍完规格才 493 字，别让刚才比它大）。
    """
    keep, total, prev_at = [], 0, None
    for r in rows:
        at = int(r["at"] or 0)
        if prev_at is not None and at and prev_at - at > RECENT_GAP:
            break                      # 跨场：再往前就不是这一场了
        txt = str(r["text"] or "")
        if total + len(txt) > RECENT_CHARS and keep:
            break
        keep.append(r)
        total += len(txt)
        prev_at = at or prev_at
    return keep      # 保持 SQL 的 DESC；read_recent 结尾会翻成正序（别再翻一次）


def read_recent(cid: str, limit: int = RECENT_LIMIT, before_id=None) -> list:
    """这个会话里最后几句（按时间正序）。只读。

    before_id 用不上时留 None：think 处理的那一轮，raw_msgs 里还没有她这次的回复。
    """
    sql = "SELECT id, role, text, at, COALESCE(name,'') AS name FROM raw_msgs WHERE cid=?"
    params = [str(cid)]
    if before_id is not None:
        sql += " AND id < ?"
        params.append(int(before_id))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    try:
        con = _connect_ro()
        try:
            rows = list(con.execute(sql, params))
            rows = _trim_recent(rows)
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [dict(r) for r in reversed(rows)]


def _gap_label(at: int) -> str:
    """空档有多久，说成人话。抄 memory2/inject.py:162 的 relative_label，剪短。"""
    t = time.localtime(int(at))
    now = time.localtime()
    d0 = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))
    d1 = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    days = int(round((d0 - d1) / 86400))
    hm = time.strftime("%H:%M", t)
    if days <= 0:
        return hm
    if days == 1:
        return f"昨天 {hm}"
    if days == 2:
        return "前天"
    if days < 60:
        return f"{days} 天前"
    return "很久以前"


def read_assoc(cid: str, who: str = "", text: str = "") -> dict:
    """联想一件。取不到就是 {}（不编，也不给她一条空记忆）。"""
    if CLIENT_DIR not in sys.path:
        sys.path.insert(0, CLIENT_DIR)
    try:
        from client import MemorydClient  # noqa: E402

        c = MemorydClient()
        if str(text or "").strip():
            r = c.call("associate", query=str(text)[:200], cid=str(cid), hops=1, budget=4)
        elif str(who or "").strip():
            r = c.call("associate", seed_kind="person", seed_id=str(who),
                       cid=str(cid), hops=1, budget=4)
        else:
            return {}
        items = [x for x in (r.get("items") or []) if x.get("kind") == "memory"]
        if not items:
            return {}
        item = items[0]
        con = _connect_ro()
        try:
            row = con.execute(
                "SELECT judgment, created_at FROM memories WHERE id=?", (str(item["id"]),)
            ).fetchone()
        finally:
            con.close()
        if not row or not (row["judgment"] or "").strip():
            return {}
        return {"text": row["judgment"].strip(), "at": int(row["created_at"] or 0),
                "score": item.get("score")}
    except Exception:  # noqa: BLE001  服务不在 / 接口变了 —— 一律当"没想起来"
        return {}


# ---------------- 从记忆侧取料（12-02 加） ----------------
# 这两块本来只在生产链路那边注入，v2 的处境一直只有【刚才】——
# 结果是她在对话里想不起任何旧事（`#462`）。取数走 memoryd 的 `inject` op：
# 注入串归记忆侧算（去重账、召回日志都在那边），这边只拿字符串。

INJECT_ON = os.getenv("V2_INJECT", "1") != "0"


def _inject(name: str, cid: str, text: str = "", who: str = "") -> str:
    """一块注入串。取不到就空串——宁可她少看见一块，也不让这一轮不出话。"""
    if not INJECT_ON:
        return ""
    try:
        if CLIENT_DIR not in sys.path:
            sys.path.insert(0, CLIENT_DIR)
        from client import MemorydClient  # noqa: E402

        r = MemorydClient(timeout=30).call("inject", block=name, cid=str(cid),
                                           text=str(text or ""), who=str(who or ""))
        return str(r.get("text") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def now_block(now: float | None = None) -> str:
    """【现在】。带日期和分钟：她要把“今晚/五点半”换算成具体时间，只给钟点不够。"""
    t = time.localtime(now) if now is not None else time.localtime()
    weekday = "一二三四五六日"[t.tm_wday]
    return f"【现在】\n  {time.strftime('%Y-%m-%d %H:%M', t)} 星期{weekday}"


def _who_said(item: dict) -> str:
    """原话是谁说的：名字(号) 优先；群里没名字给(号)；私聊里就是「他」。"""
    name = str(item.get("name") or "").strip()
    qq = str(item.get("qq") or "").strip()
    if name and qq:
        return f"{name}({qq})"
    if name:
        return name
    if qq and "Group" in str(item.get("scope") or ""):
        return f"({qq})"
    return "他"


def _group_id(cid: str) -> str:
    """cid → 群号；不是群聊给空串（照 `hybrid.scope_of` 的认法）。"""
    raw = str(cid or "")
    if "GroupMessage" not in raw:
        return ""
    tail = raw.split(":")[-1]
    if "_" in tail:
        return tail.split("_", 1)[1]
    return tail if tail.isdigit() else ""


_PRONOUN_HE = re.compile(r"(?<!其)他(?!们|人|乡|日)")


def owner_private(item: dict, cid: str = "") -> bool:
    """群聊里这一条是不是用户私聊留下的记忆。"""
    if not _group_id(cid):
        return False
    scope = str(item.get("scope") or "")
    user = str(item.get("user_qq") or "")
    if scope.startswith("private") or (not scope and user and user != _group_id(cid)):
        if not user and ":" in scope:
            user = scope.split(":", 1)[1]
        return user == OWNER_QQ
    return False


def clean_pronoun(text: str, item: dict, cid: str = "") -> str:
    """群聊里的用户私聊记忆：正文的「他」写回「用户」，不留裸代词。"""
    if not owner_private(item, cid):
        return text
    return _PRONOUN_HE.sub("用户", text)


def _origin_tag(item: dict, cid: str = "") -> str:
    """群聊里给浮现的记忆标来源：跟谁说的、在哪说的。

    只在群聊里加；用户私聊里不加（那里的记忆本来就是跟他说的）。
    """
    cur_gid = _group_id(cid)
    if not cur_gid:
        return ""
    scope = str(item.get("scope") or "")
    user = str(item.get("user_qq") or "")
    if scope.startswith("private") or (not scope and user and user != cur_gid):
        if not user and ":" in scope:
            user = scope.split(":", 1)[1]
        if user == OWNER_QQ:
            return "跟用户私下说的"
        if user:
            return f"跟({user})私下说的"
        return "私下说的"
    if scope.startswith("group"):
        gid = scope.split(":", 1)[1] if ":" in scope else ""
        where = "这个群里" if gid == cur_gid else (f"群 {gid} 里" if gid else "别的群里")
        sqq = str(item.get("speaker_qq") or "").strip()
        sname = str(item.get("speaker_name") or "").strip()
        speaker = f"{sname}({sqq})" if sqq and sname else (sname or (f"({sqq})" if sqq else ""))
        return f"在{where}" + (f"，{speaker}说的" if speaker else "说的")
    return ""


def _source_head(item: dict, cid: str = "") -> str:
    """记忆的来源标在类型后面：群里的必须带说话人，不然她当成自己记的。

    12-06：`【刚想起来的】` 里原来只有 `[事件]`，群聊别人的记忆会以"她记得"的
    样子出现——她分不清那是谁说的事。梦境和情感是她自己的，不挂来源。
    """
    kind = str(item.get("type") or "记忆")
    scope = str(item.get("scope") or "")
    if kind == "原话":
        return f"原话·{_who_said(item)}"
    if scope.startswith("group"):
        # 说话人由记忆侧认出来（`store._attach_speaker`）：摘要开头的号 ≠ 群号才是人。
        # 认不出就只标"群里的"——宁可少一个名字，不能把群号当成人。
        sqq = str(item.get("speaker_qq") or "").strip()
        sname = str(item.get("speaker_name") or "").strip()
        gid = scope.split(":", 1)[1] if ":" in scope else ""
        cur_gid = _group_id(cid)
        where = ""
        if cur_gid and gid:
            where = "在这个群里" if gid == cur_gid else f"在群 {gid} 里"
        who = ""
        if sqq and sname:
            who = f"{sname}({sqq}) 说的"
        elif sqq:
            who = f"({sqq}) 说的"
        if where or who:
            return f"{kind}·" + "，".join(x for x in (where, who) if x)
        return f"{kind}·群里的"
    if _group_id(cid) and (scope.startswith("private") or scope == ""):
        if scope == "" and not item.get("user_qq"):
            return kind
        user = str(item.get("user_qq") or "")
        if not user and ":" in scope:
            user = scope.split(":", 1)[1]
        if user == OWNER_QQ:
            return f"{kind}·跟用户私下说的"
        if user:
            return f"{kind}·跟({user})私下说的"
        return f"{kind}·私下说的"
    return kind


def surface_block(items, cid: str = "") -> str:
    """【我想起来的】。这一轮按线索浮上来的记忆（含没落地的账）。

    一条只占一行：时间 / 状态标记 / 正文；未落地的账第一次浮出可带当时猜的那句。
    它只是想起，不是命令——话怎么接仍由她自己。群聊里多标「跟谁说的、在哪说的」。
    """
    lines = []
    for it in items or []:
        text = " ".join(str(it.get("text") or "").split())[:200]
        text = clean_pronoun(text, it, cid)
        if not text:
            continue
        state = str(it.get("state") or "history")
        kind = str(it.get("kind") or it.get("type") or "")
        tags = []
        if state == "awaiting":
            tags.append("还没落地")
        if kind == "梦":
            tags.append("梦，不是真事")
        at = int(it.get("when") or it.get("created_at") or 0)
        if state == "awaiting":
            due = int(it.get("expect_at") or 0)
            if due:
                tags.append("约在 " + time.strftime("%m-%d %H:%M", time.localtime(due)))
            elif at:
                tags.append(time.strftime("%m-%d %H:%M", time.localtime(at)))
        elif at:
            tags.append(time.strftime("%m-%d %H:%M", time.localtime(at)))
        origin = _origin_tag(it, cid)
        if origin:
            tags.append(origin)
        head = "｜".join(tags)
        ctx = ""
        if state == "awaiting":
            # 12-20：把开账时他那几句原话带回来（存在现有 reasoning 里）。
            # 昨晚「他中午起床」不是账本身，但决定这件事该怎么接。
            reasoning = str(it.get("reasoning") or "")
            if "｜他说：" in reasoning:
                ctx = " ".join(reasoning.split("｜他说：", 1)[1].split())[:80]
        body = text + (f"；那会儿他说：{ctx}" if ctx else "")
        line = f"  · （{head}）{body}" if head else f"  · {body}"
        lines.append(line)
    if not lines:
        return ""
    return "【我想起来的】\n" + "\n".join(lines)


def basis_block(items) -> str:
    """【这轮依据】。appraise 交过来的、这一轮开口可能要用的事实（0-3 条）。"""
    lines = []
    for it in items or []:
        if isinstance(it, dict):
            what = " ".join(str(it.get("what") or "").split())
            source = " ".join(str(it.get("source") or "").split())
        else:
            what = " ".join(str(it or "").split())
            source = ""
        if not what and source:
            what, source = source, ""
        if not what:
            continue
        # 原文在前：它是他这一轮/画像的原话；what 只是模型给的摘要，不能盖过原文。
        if source and source != what:
            lines.append(f"  · 原文：{source}")
            lines.append(f"    摘要：{what}")
        elif source:
            lines.append(f"  · 原文：{source}")
        else:
            lines.append(f"  · {what}")
        if len(lines) >= 6:
            break
    if not lines:
        return ""
    return "【这轮依据】\n" + "\n".join(lines)


def unknown_block(items) -> str:
    """【这轮查无】。他问了、但处境+画像+翻到的里都没有的事。"""
    lines = []
    for x in items or []:
        name = " ".join(str(x or "").split())
        if name:
            lines.append(f"  · {name}")
        if len(lines) >= 3:
            break
    if not lines:
        return ""
    return "【这轮查无】\n" + "\n".join(lines)


def account_block(items, note: str = "", subject: str = "") -> str:
    """【还挂着的账】。当前还挂着的那一笔（只读）：约在何时 + 原句。"""
    lines = []
    for it in items or []:
        text = " ".join(str(it.get("text") or "").split())
        if subject:
            text = _PRONOUN_HE.sub(subject, text)
        if not text:
            continue
        when = int(it.get("expect_at") or 0)
        when_s = time.strftime("%m-%d %H:%M", time.localtime(when)) if when else ""
        head = f"约在 {when_s}｜" if when_s else ""
        lines.append(f"  {head}「{text[:60]}」")
        if len(lines) >= 1:
            break
    if not lines:
        return ""
    title = "【还挂着的账】" + (f"（对 {subject}）" if subject else "")
    out = title + "\n" + "\n".join(lines)
    if note:
        out += "\n  " + note
    return out


def recalled_block(rows, limit: int = 5, cid: str = "") -> str:
    """【刚想起来的】。她自己点名要翻的旧事——只给开口那一次（12-06）。

    跟【相关记忆】的区别是**谁发起**：那一块是按他这句话推过来的，这一块是她
    在"想"的时候自己点的。所以它不进 think（她已经想完了），只在出口摆出来。
    """
    lines = []
    for r in rows or []:
        body = " ".join(str(r.get("judgment") or "").split())
        if not body:
            continue
        if r.get("type") != "原话":
            body = clean_pronoun(body, r, cid)
        # 正文开头的号换成名字：她认号不认人，数字摆在那儿等于没写
        lead, lead_name = r.get("lead_qq"), r.get("lead_name")
        if lead and lead_name and body.startswith(str(lead)):
            body = f"{lead_name}({lead})" + body[len(str(lead)):]
        body = body[:110]
        if r.get("type") == "梦":
            # 12-10：梦被她当成两个人的共同经历，拿梦里那句向他要准话。
            # 标一句，让她知道这是自己做的梦——不是替他记的账（`#572`）
            body = "（我做的梦，不是真事）" + body
        when = ""
        try:
            at = float(r.get("created_at") or 0)
            if at:
                when = f"（{time.strftime('%m-%d', time.localtime(at))}）"
        except Exception:  # noqa: BLE001
            when = ""
        if r.get("type") == "这场":
            # 12-14 回忆第一步：她先想起来的是"有这么一场"，不是一句话。
            # 带时间、几轮、一句概括——这层叫"熟"，细节在下一拍才翻。
            meta = [x for x in (r.get("when"), (f"{int(r['turns'])} 轮" if r.get("turns") else "")) if x]
            head = "（" + "，".join(meta) + "）" if meta else ""
            lines.append(f"· [我想起的这一场]{head} {body}")
        elif r.get("type") == "原话":
            # 原话里常自带"名字(号)："前缀（插件入库时加的），标签已经写了，正文去掉
            body = re.sub(r"^[^\s：]{1,16}(\(\d{5,}\))?：", "", body).strip() or body
            who = "我" if r.get("role") == "bot" else _who_said(r)
            stamp = ""
            try:
                stamp = time.strftime("%m-%d %H:%M ", time.localtime(float(r.get("created_at") or 0)))
            except Exception:  # noqa: BLE001
                stamp = ""
            lines.append(f"· [原话·{who}] {stamp}{body}")
        else:
            head = f"[{_source_head(r, cid)}]"
            lines.append(f"· {head} {body}{when}")
        if len(lines) >= limit:
            break
    if not lines:
        return ""
    return "【刚想起来的】\n" + "\n".join(lines)


def profile_block(cid: str, text: str = "", who: str = "") -> str:
    """【你了解的】。他的人/群摘要——稳定事实，每轮都在。"""
    return _inject("entity", cid, text, who=who)


# ---------------- 拼 ----------------

def selfnote_block() -> str:
    """【我是谁】。自述那几句：先是谁，再是什么心情。

    只读、只取 slow + 没重复的 mid；读不到 / 关掉 / 空表 → 空块
    （跟镜像同理：没有就不出，不编一句顶上去）。
    """
    try:
        return selfnote.block()
    except Exception:  # noqa: BLE001
        return ""


def self_block(value=None, store=None, now=None) -> str:
    """【我心里这会儿】。value 是给实验用的固定初值，store 是真实累积。

    12-21：value/store 都没给时读真实 state/mood.json（以前落到 render(0.0)
    永远「平常」，谁忘了传 store 就静默降级）。
    """
    if store is None and value is None:
        store = _load_mood()
    if store is not None:
        line = mood.line(store, now)
        ruler = mood.ruler(store, now)
    else:
        v = 0.0 if value is None else float(value)
        line = mood.render(v)
        ruler = mood.ruler_for(v)
    out = ["【我心里这会儿】", f"{line}。"]
    if ruler:
        out.append(ruler)
    return "\n".join(out)


def mirror_block(who: str, now: float | None = None, label: str = "") -> str:
    """【我猜对方怎么看我】。一句，夜里做梦时整句重写（`#444`/`#445`）。

    没写过就是空块——一句都不编。**两个调用都读**：它是个看法，不是一个说法，
    think 理解他那句话的时候也该带着它。
    """
    try:
        return mirror.block(who, now, label=label)
    except Exception:  # noqa: BLE001  读不到就当没有（这一轮不因此不出话）
        return ""


def speaker_label(who: str, name: str = "", group: bool = False) -> str:
    """群聊里给当前说话人的明确称呼；私聊返回空（那边只有一个「他」）。"""
    if not group:
        return ""
    qq = str(who or "").strip()
    nm = str(name or "").strip()
    if nm and qq:
        return f"{nm}({qq})"
    if qq == OWNER_QQ:
        return f"用户({qq})"
    return f"群友({qq})" if qq else "群友"


def group_speaker_note(cid: str, who: str, name: str = "") -> str:
    """群聊预置：先把这一轮说话的人钉死，后面规则里的「他」不再漂。"""
    if not _group_id(cid):
        return ""
    label = speaker_label(who, name, group=True)
    return (
        "【群里谁是谁】\n"
        f"这条消息是 {label} 发的；下面规则里说的「他」「他这句」「对方」都指 {label}。\n"
        "别的群友说话前面带名字，别把不同的人串成一个人。\n"
        "【我是谁】里的「他」是用户。记忆里标「跟用户私下说的」，里面的「他」是用户；没标来源的「他」别当成用户。"
    )


def _state_pieces(cid: str, who: str, *, value=None, store=None, body_store=None,
                  scene_block=None, scene_data=None, include_now: bool = True,
                  mark_body: bool = False, now: float | None = None,
                  group: bool = False) -> dict:
    """此刻状态六块（不拼序，交给 manifest / state_block）。"""
    if scene_block is None:
        scene_block = scene.block(cid, scene_data if scene_data is not None else scene.load())
    body_text = ""
    if BODY_ON:
        bstore = body_store if body_store is not None else body.load()
        body_text = body.render(bstore, mark=bool(mark_body), group=group)
    label = speaker_label(who, group=group)
    return {
        "now": now_block(now) if include_now else "",
        "identity": selfnote_block(),
        "mood": self_block(value=value, store=store, now=now),
        "body": body_text,
        "scene": scene_block,
        "mirror": mirror_block(who, now, label=label),
    }


def state_block(cid: str, who: str, *, value=None, store=None, body_store=None,
                scene_block=None, scene_data=None, include_now: bool = True,
                mark_body: bool = False, now: float | None = None) -> str:
    """标准内在状态块（两个通道同一份来源/顺序）：

    【现在】→【我是谁】→【我心里这会儿】→【我这里】→【这会儿的样子】→【我猜对方怎么看我】

    缺的块自动空。说侧要传投影后的 store/body_store/scene_block，appraise 用
    state 现状。mark_body=True 只在说侧投影时给：身体露出的配额记在传进来的
    body_store 上（调用方随后把同一份存盘）。不在这里落盘：调用方自己存。
    """
    return compose(*_state_pieces(cid, who, value=value, store=store,
                                  body_store=body_store, scene_block=scene_block,
                                  scene_data=scene_data, include_now=include_now,
                                  mark_body=mark_body, now=now).values())


def assoc_block(item) -> str:
    item = item or {}
    text = str(item.get("text") or "").strip()
    if not text:
        return ""
    at = int(item.get("at") or 0)
    head = f"（{_gap_label(at)}）" if at else ""
    return "【我想起一件事】\n" + f"  {head}{text[:ASSOC_CHARS]}"


def _gap(seconds: float) -> str:
    """多久 → 一句话（几分/几小时/几天）。"""
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} 分钟"
    if minutes < 60 * 24:
        h, m = divmod(minutes, 60)
        return f"{h} 小时" if not m else f"{h} 小时 {m} 分"
    return f"{minutes // 1440} 天"


def compose(*blocks) -> str:
    return "\n\n".join(b for b in blocks if b).strip()


def him_label(cid: str, group: bool = False) -> str:
    """没名字的那一方怎么称呼。

    群里那些**老的原话**没存发言人名字（`name` 列 12-01 才加），叫「对方」
    等于把张三说成用户；叫「群友」至少不冒充谁（`#441`）。私聊永远是「对方」。
    """
    return "群友" if (group or ":GroupMessage:" in str(cid)) else "对方"


# ---------------- 注入 manifest（唯一顺序 / 观众 / 去重口径）----------------
# rank 越大越靠近他这句（稳定→眼前）。audience: both / appraise / speak。
# 加块只改这张表 + compose_round 的取数；入口只给数据，不自己拼块。
MANIFEST = [
    {"id": "rules", "rank": 0, "audience": "both", "role": "rule", "source": "entry/spec"},
    {"id": "task", "rank": 10, "audience": "both", "role": "instruction", "source": "entry"},
    {"id": "now", "rank": 20, "audience": "both", "role": "state", "source": "clock"},
    {"id": "identity", "rank": 30, "audience": "both", "role": "self", "source": "selfnote"},
    {"id": "mood", "rank": 40, "audience": "both", "role": "state", "source": "mood store/projection"},
    {"id": "body", "rank": 50, "audience": "both", "role": "state", "source": "body store/projection"},
    {"id": "scene", "rank": 60, "audience": "both", "role": "state", "source": "scene store/projection"},
    {"id": "mirror", "rank": 70, "audience": "both", "role": "state", "source": "mirror"},
    {"id": "scene_history", "rank": 80, "audience": "both", "role": "history", "source": "entry"},
    {"id": "profile", "rank": 90, "audience": "appraise", "role": "fact", "source": "memory profile"},
    {"id": "prev", "rank": 100, "audience": "both", "role": "history",
     "source": "场级 episode（上一场）"},
    {"id": "surface", "rank": 120, "audience": "appraise", "role": "memory", "source": "surface",
     "dedupe": "drop account ids + 画像 when profile on"},
    {"id": "account", "rank": 130, "audience": "both", "role": "account", "source": "expect",
     "dedupe": "id matches surface"},
    {"id": "assoc", "rank": 140, "audience": "appraise", "role": "memory", "source": "assoc"},
    {"id": "basis", "rank": 160, "audience": "speak", "role": "evidence", "source": "felt"},
    {"id": "unknown", "rank": 170, "audience": "speak", "role": "evidence", "source": "felt"},
    {"id": "decision", "rank": 180, "audience": "speak", "role": "decision", "source": "felt/account"},
    {"id": "peer", "rank": 190, "audience": "both", "role": "peer", "source": "entry"},
]
_ORDER = [m["id"] for m in sorted(MANIFEST, key=lambda m: int(m["rank"]))]
_AUD = {m["id"]: m["audience"] for m in MANIFEST}


def _surface_filtered(items, account_items, profile_text: str) -> list:
    """去重：账只在 account 块（不在浮现里重复）；有画像时浮现不再放画像。"""
    acct_ids = {str(it.get("id")) for it in (account_items or [])
                if isinstance(it, dict) and it.get("id")}
    has_prof = bool(str(profile_text or "").strip())
    out = []
    for it in items or []:
        if isinstance(it, dict):
            if acct_ids and str(it.get("id") or "") in acct_ids:
                continue
            if has_prof and str(it.get("kind") or "") == "画像":
                continue
        out.append(it)
    return out


def compose_round(cid: str, who: str, channel: str = "appraise", *,
                  rules=(), task: str = "",
                  include_now: bool = True,
                  value=None, store=None, body_store=None,
                  scene_block=None, scene_data=None, mark_body: bool = False,
                  profile_text: str = "", prev_text: str = "", surface_items=None,
                  account_items=None, account_note: str = "",
                  assoc_item=None, scene_history: str = "",
                  group: bool = False,
                  basis_items=None, unknown_items=None,
                  decision_text: str = "", peer_text: str = "",
                  now: float | None = None) -> str:
    """唯一注入拼装：按 MANIFEST 顺序取此刻状态/记忆/依据/外部，过滤观众 + 去重。

    入口只给数据（rules/task/state/memory/evidence/peer）；不要再自己排块。
    - rules: 字符串或列表，放最前（spec、风格/写法、边界、手边工具说明）。
    - 本场原话不在这里：由调用方用 `situation/scene_flow.py` 变成 role messages，
      放在这条 prompt 之前（作为同一次调用的 messages 前缀）。
    - prev_text: 新场开头、她还没开口之前的【上一场】。
    - surface 与 account 按 id 去重；profile 有字时 surface 不再放画像。
    """
    st = _state_pieces(cid, who, value=value, store=store, body_store=body_store,
                       scene_block=scene_block, scene_data=scene_data,
                       include_now=include_now, mark_body=mark_body, now=now,
                       group=group)
    if rules is None:
        rules_txt = ""
    elif isinstance(rules, str):
        rules_txt = rules.strip()
    else:
        rules_txt = "\n\n".join(str(x).strip() for x in rules if str(x or "").strip())
    surface_items = _surface_filtered(surface_items, account_items, profile_text)
    surface_txt = surface_block(surface_items, cid=cid) if surface_items else ""
    acct_txt = account_block(
        account_items,
        note=(account_note if channel == "speak" else ""),
        subject=speaker_label(who, group=group),
    )
    peer_txt = ""
    if str(peer_text or "").strip():
        head = "【群里刚说的这些】" if group else "【对方刚发来的这句】"
        peer_txt = head + str(peer_text)
    task_txt = ("【这轮任务】\n" + str(task).strip()) if str(task or "").strip() else ""
    blocks = {
        "rules": rules_txt,
        "task": task_txt,
        "now": st["now"],
        "identity": st["identity"],
        "mood": st["mood"],
        "body": st["body"],
        "scene": st["scene"],
        "mirror": st["mirror"],
        "scene_history": (("【之前说过】\n" + str(scene_history).strip())
                          if str(scene_history or "").strip() else ""),
        "profile": str(profile_text or "").strip(),
        "prev": str(prev_text or "").strip(),
        "surface": surface_txt,
        "account": acct_txt,
        "assoc": assoc_block(assoc_item) if assoc_item else "",
        "basis": basis_block(basis_items) if channel == "speak" else "",
        "unknown": unknown_block(unknown_items) if channel == "speak" else "",
        "decision": (("【这轮已定】\n  · " + str(decision_text).strip())
                     if (channel == "speak" and str(decision_text or "").strip()) else ""),
        "peer": peer_txt,
    }
    parts = []
    for bid in _ORDER:
        aud = _AUD.get(bid, "both")
        if aud != "both" and aud != channel:
            continue
        txt = blocks.get(bid) or ""
        if txt:
            parts.append(txt)
    return compose(*parts)


def build(cid: str, who: str, *, value=None, store=None,
          assoc: bool = False,
          group: bool = False,
          enrich: bool = False, his_text: str = "", body_store=None,
          prev_text: str = "", scene_block: str = "",
          surface_items=None, current_only: bool = False,
          basis_items=None, unknown_items=None, account_items=None,
          decision_text: str = "", mark_body: bool = False) -> str:
    """兼容壳：旧调用只给数据，统一转给 compose_round（不再自己排块）。

    current_only=True 旧名=说侧（speak）；否则=潜意识（appraise）。
    """
    channel = "speak" if current_only else "appraise"
    assoc_item = read_assoc(cid, who) if (assoc and not current_only) else None
    return compose_round(
        cid, who, channel,
        include_now=enrich, value=value, store=store, body_store=body_store,
        scene_block=scene_block, mark_body=mark_body,
        profile_text=(profile_block(cid, his_text, who=who) if (enrich and not current_only) else ""),
        prev_text=prev_text,
        surface_items=(surface_items if not current_only else None),
        account_items=account_items,
        account_note=("（只给你心里有数，不一定要提）" if current_only else ""),
        assoc_item=assoc_item,
        group=group,
        basis_items=(basis_items if current_only else None),
        unknown_items=(unknown_items if current_only else None),
        decision_text=(decision_text if current_only else ""),
        peer_text="",
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cid", required=True)
    ap.add_argument("--who", default="")
    ap.add_argument("--mood", type=float, default=0.0, help="实验用的固定心情值（−1～+1）")
    ap.add_argument("--assoc", action="store_true", help="带上联想（默认关）")
    args = ap.parse_args()
    print(build(args.cid, args.who, value=args.mood, assoc=args.assoc))


if __name__ == "__main__":
    main()
