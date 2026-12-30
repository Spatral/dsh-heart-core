"""唯一碰 SQL 的地方。

三条规矩：
1. 只读模式用 `?mode=ro` 打开 —— 开关关了的时候，代码里想写也写不进去。
2. 和 QQ 插件同一套表、同一套切词、同一套 bm25，不回滚成"另一份记忆"。
3. 每个请求一条连接（插件的做法）：短事务、busy_timeout、写完就关，不和插件抢锁。
"""
import json
import os
import re
import sqlite3
import time
import uuid

import config
import erase as ERASE
from bigrams import bigrams
import hybrid
import links as LINKS
from log import log
import nodes
import reinforce as REINFORCE
import strength

# 账 = `memories` 的一条。两个参数缺一不可：`judgment` 写"她在等什么"，
# `predict` 写"她以为他会怎么应"（`ops.db #381`：合成一栏就算不出意外度）。
EXPECT_TYPES = ("期望", "期待")
# 未落地的账走自己的语义下限（12-16）：短锚点与他的接话常常零共同二元组。
EXPECT_COS_MIN = float(os.getenv("MEM_EXPECT_COS_MIN", "0.55"))

READ_ERRORS = {
    "FORBIDDEN": "memoryd 只读（MEMORYD_WRITE=0）：现在不写库，等 QQ 插件停写再开",
}

# 12-20：自己的约定/打算才以「我」开头；「我等他…」仍是等他的账（15:41 现场踩到）。
_WAIT_ANCHOR_RE = re.compile(
    r"^我(?:还|在|正|一直|就|没|没有|还没)*"
    r"(?:等(?:着|待)?(?:他|她|你|TA|ta|用户|对方|回来)|"
    r"等到(?:他|她|你|TA|ta|用户|对方|回来)?|"
    r"见(?:到|着)?(?:他|她|你|TA|ta|用户|对方))")


def _is_own_anchor(anchor: str) -> bool:
    a = str(anchor or "").strip()
    return a.startswith("我") and not _WAIT_ANCHOR_RE.match(a)

# ---- episode 的列白名单 ----
#
# 只给 `episode_open` 用：陌生列名不写进库、类型按这张表转，省得客户端一个拼错
# 就静默写一列脏数据。合并/收尾各有自己的 op，不走"改一列"的通用通道。
EPISODE_OPEN_COLUMNS = {
    "id": "text", "cid": "text", "qq": "text", "scope": "text",
    "start_at": "int", "end_at": "int", "turns": "int",
    "summary": "text", "feeling": "text", "mood": "text", "mood_tag": "text",
    "open_loop": "text", "status": "text", "merged_into": "text",
    "embedding": "text", "created_at": "int", "source": "text",
    # 2026-11-18 另一条线加的「深刻度」（ops.db #133）：抽取时判 1-5，写库时带上
    "impact": "int",
    # 镜像的原始读数（`#407`）：只存原值，不在这里算比例
    "answered": "text", "waited_min": "int",
}


class StoreError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Store:
    def __init__(self, db_path: str | None = None, write: bool | None = None):
        self.db_path = db_path or config.DB_PATH
        self.write = config.WRITE if write is None else write

    # ---- 连接 ----

    def connect(self):
        if self.write:
            if not os.access(self.db_path, os.W_OK):
                raise StoreError("DB_NOT_WRITABLE", f"{self.db_path} 不可写（属主多半是 root）")
            con = sqlite3.connect(self.db_path, timeout=config.BUSY_TIMEOUT_MS / 1000)
            con.execute("PRAGMA journal_mode=DELETE")
        else:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=config.BUSY_TIMEOUT_MS / 1000)
        con.execute(f"PRAGMA busy_timeout={config.BUSY_TIMEOUT_MS}")
        return con

    def require_write(self) -> None:
        if not self.write:
            raise StoreError("READ_ONLY", READ_ERRORS["FORBIDDEN"])

    # ---- health ----

    def health(self) -> dict:
        counts = {}
        with self.connect() as con:
            for table in ("memories", "episodes", "raw_msgs", "entities", "links"):
                try:
                    counts[table] = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                except sqlite3.DatabaseError:
                    counts[table] = None
            fts = con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='memories_fts'"
            ).fetchone()[0]
        return {
            "db": self.db_path,
            "write": bool(self.write),
            "counts": counts,
            "fts": bool(fts),
        }

    # ---- 召回（记忆真身：memories + bm25）----

    def _blend_strength(self, items: list[dict], limit: int) -> list[dict]:
        """相关度 × 鲜度排序。

        乘算，不是加算：加算会让一条很"熟"但不相干的记忆压过正相关的。
        `factor = 1 + 2*w*(r-0.5)`，w 默认 0.2 → 0.8~1.2。r 是现算的鲜度
        （`S`/`S_at` → `strength.freshness`）：会掉、会被召回推上去，老而不被想起的自然沉底。
        """
        if not items:
            return items
        w = float(os.getenv("MEMORYD_STRENGTH_MIX", "0.2"))
        if w <= 0:
            return items[:limit]
        now = int(time.time())
        for it in items:
            r = strength.freshness(float(it.get("S") or 0), int(it.get("S_at") or 0), now)
            factor = 1.0 + 2.0 * w * (r - 0.5)
            it["score"] = round(max(1e-9, float(it.get("score") or 0)) * factor, 3)
        items.sort(key=lambda x: -(x.get("score") or 0))
        return items[:limit]

    def recall(self, query: str, k: int = 8, user_qq: str | None = None,
               scope: str | None = None, since: int | None = None,
               until: int | None = None, vector: bool = False,
               type_: str | None = None) -> list[dict]:
        """按字 / 按意思找记忆。

        `since`/`until`（12-06 A）：时间窗，闭开区间。她说"昨晚"，先把候选压到那一段
        再算相关——时间是她唯一一定会写对的锚，纯相似度给不了这个。
        `vector=True`：BM25 与向量 RRF 融合。纯向量会把"同话题"排上来
        （"半句说完"之于"昨晚那句"），融合后两种都留，让文档自己的话去争。
        `type_`：只在这个类型里找（12-19：旧场找“了结”时不跟普通事件抢前 10 位）。
        """
        query = (query or "").strip()
        grams = bigrams(query, drop_stopwords=True)
        if not grams and not vector:
            return []
        limit = max(1, min(int(k or 8), config.RECALL_LIMIT_MAX))
        take = min(max(limit * 4, limit), 200)

        filters = ["m.active=1"]
        fparams: list = []
        if user_qq:
            filters.append("(m.user_qq=? OR m.user_qq='')")
            fparams.append(user_qq)
        if scope:
            filters.append("m.scope=?")
            fparams.append(scope)
        if type_:
            filters.append("m.type=?")
            fparams.append(str(type_))
        if since:
            filters.append("COALESCE(m.created_at,0) >= ?")
            fparams.append(int(since))
        if until:
            filters.append("COALESCE(m.created_at,0) < ?")
            fparams.append(int(until))

        where = (" AND ".join(["memories_fts MATCH ?"] + filters)) if grams \
            else " AND ".join(filters)
        params = ([grams] if grams else []) + fparams

        with self.connect() as con:
            fts_items: list[dict] = []
            if grams:
                sql = (
                    "SELECT m.id,m.user_qq,m.type,m.scope,m.judgment,m.reasoning,m.tags,"
                    "bm25(memories_fts) AS score,m.created_at,m.S,m.S_at,"
                    "COALESCE(m.predict,''),COALESCE(m.awaiting,0),"
                    "COALESCE(m.expect_at,0),COALESCE(m.impact,0) "
                    "FROM memories_fts JOIN memories m ON m.rowid=memories_fts.rowid "
                    f"WHERE {where} ORDER BY score LIMIT ?"
                )
                rows = con.execute(sql, params + [take]).fetchall()
                if not rows:
                    # MATCH 是 AND 语义：长句里一个词没命中就全查不到，退一步用 OR
                    alt = sql.replace("MATCH ?", "MATCH ?")
                    rows = con.execute(alt, [" OR ".join(grams.split())] + fparams + [take]).fetchall()
                fts_items = [self._item_of(r) for r in rows]
            vec_items = self._vector_items(con, query, filters, fparams, take) if vector else []

        names = self._names() if vector else {}
        if not vector:
            return self._blend_strength(fts_items, limit)
        if (since is None and until is None and len(grams.split()) <= 2
                and not any(w in query for w in ("昨晚", "昨天", "前天", "今天", "刚才", "上次"))):
            # "那件事"这种：没有时间、字面也不够查，返回空比返回话题强
            return []
        if not vec_items:
            kept = [it for it in fts_items if self._keep(grams, it)]
            for it in kept:
                self._attach_speaker(it, names)
            return self._blend_strength(kept, limit)
        fused = self._rrf(fts_items, vec_items, max(limit * 3, 9))
        kept = [it for it in fused if self._keep(grams, it)]
        for it in kept:
            self._attach_speaker(it, names)
        return self._blend_strength(kept, limit)

    @staticmethod
    def _keep(grams: str, item: dict, min_cover: float = 0.15,
              min_cos: float = 0.65) -> bool:
        """下限：字面至少沾上一点，或者语义强到能自己站住。

        12-06 实测：余弦在这套短中文摘要上被压平了（0.5-0.68，噪音和正解差不多），
        所以不能单靠它；覆盖率才是能分开的那把尺（正解 0.29-0.43，噪音 0.00）。
        只对 `vector=True`（她自己翻）生效，老的按字召回一个字不动。
        """
        g = (grams or "").split()
        text = f"{item.get('judgment') or ''} {item.get('tags') or ''}"
        matched = sum(1 for x in g if x in text)
        is_expect = str(item.get("type") or "") in EXPECT_TYPES
        cos = float(item.get("cos") or 0)
        if matched < (2 if len(g) >= 4 else 1):
            if not (is_expect and cos >= EXPECT_COS_MIN):
                return False      # 一共就沾一个二字组：那是巧合，不是同一件事
        cover = matched / len(g) if g else 0.0
        return (cover >= min_cover or cos >= min_cos
                or (is_expect and cos >= EXPECT_COS_MIN))

    _NAME_CACHE: tuple = (0.0, {})

    def _names(self) -> dict:
        """qq → 群里的名字。从原话表里取（插件入库时带的），60 秒缓存。"""
        ts, cache = Store._NAME_CACHE
        if cache and time.time() - ts < 60:
            return cache
        try:
            with self.connect() as con:
                rows = con.execute(
                    "SELECT qq,name FROM raw_msgs WHERE name!='' "
                    "GROUP BY qq ORDER BY MAX(at) DESC LIMIT 500"
                ).fetchall()
            cache = {str(q): str(n) for q, n in rows}
        except Exception:  # noqa: BLE001
            cache = {}
        Store._NAME_CACHE = (time.time(), cache)
        return cache

    @staticmethod
    def _attach_speaker(item: dict, names: dict) -> None:
        """摘要开头那个号是谁：给名字，群里还要分清"谁说的"和"关于谁"。

        群里的 `user_qq` 存的是群号——群号不是人，不能拿去当说话人；
        摘要开头的号 ≠ 群号，才是说话人。私聊里的号是"这条说的是谁"，
        只用来把正文里的数字换成名字。
        """
        m = re.match(r"^\s*(\d{5,})\b", str(item.get("judgment") or ""))
        if not m:
            return
        lead = m.group(1)
        name = names.get(lead, "")
        if name:
            item["lead_qq"] = lead
            item["lead_name"] = name
        scope = str(item.get("scope") or "")
        if scope.startswith("group") and lead != str(item.get("user_qq") or ""):
            item["speaker_qq"] = lead
            item["speaker_name"] = name

    @staticmethod
    def _item_of(r) -> dict:
        awaiting = int(r[12] or 0)
        return {
            "id": r[0],
            "user_qq": r[1],
            "type": r[2],
            "scope": r[3],
            "judgment": r[4],
            "reasoning": r[5],
            "tags": r[6],
            "score": round(-r[7], 3) if r[7] is not None else 0.0,
            "created_at": r[8],
            "S": r[9],
            "S_at": r[10],
            "predict": str(r[11] or ""),
            "awaiting": awaiting,
            "expect_at": int(r[13] or 0),
            "impact": int(r[14] or 0),
            "state": "awaiting" if awaiting else "history",
        }

    def _vector_items(self, con, query: str, filters: list, fparams: list,
                      take: int) -> list[dict]:
        """窗口内按余弦取候选。embedding 不可用时返回 []（调用方退回纯 BM25）。"""
        import embed  # 延迟导入：多数请求不走这条路，别让缺密钥的机器连库都打不开

        qv = (embed.embed([query], timeout=1.2, cool=False) or [None])[0]
        if not qv:
            return []
        sql = (
            "SELECT m.id,m.user_qq,m.type,m.scope,m.judgment,m.reasoning,m.tags,0.0,"
            "m.created_at,m.S,m.S_at,COALESCE(m.predict,''),COALESCE(m.awaiting,0),"
            "COALESCE(m.expect_at,0),COALESCE(m.impact,0),m.embedding "
            f"FROM memories m WHERE {' AND '.join(filters)} "
            "AND m.embedding IS NOT NULL ORDER BY COALESCE(m.created_at,0) DESC LIMIT 200"
        )
        out = []
        for r in con.execute(sql, fparams).fetchall():
            try:
                vec = json.loads(r[15]) if r[15] else None
            except Exception:  # noqa: BLE001
                vec = None
            if not vec:
                continue
            cos = embed.cosine(qv, vec)
            if cos <= 0.25:
                continue
            item = self._item_of(r)
            item["score"] = round(cos, 3)
            item["cos"] = round(cos, 3)
            out.append(item)
        out.sort(key=lambda x: -(x.get("score") or 0))
        return out[:take]

    @staticmethod
    def _rrf(fts_items: list, vec_items: list, limit: int, k: int = 60) -> list[dict]:
        """倒数排名融合：两路各自的"第几名"相加，谁的排名都靠前谁上去。"""
        merged: dict = {}
        for rank, it in enumerate(fts_items):
            key = str(it.get("id"))
            e = merged.setdefault(key, dict(it, how="fts"))
            e["score"] = float(e.get("score") or 0) * 0 + 1.0 / (k + rank + 1)
        for rank, it in enumerate(vec_items):
            key = str(it.get("id"))
            if key in merged:
                merged[key]["score"] = float(merged[key]["score"]) + 1.0 / (k + rank + 1)
                merged[key]["cos"] = it.get("cos")
                merged[key]["how"] = "both"
            else:
                merged[key] = dict(it, how="vec", score=1.0 / (k + rank + 1))
        out = sorted(merged.values(), key=lambda x: -(x.get("score") or 0))
        return out[:limit]

    def raw_delete(self, ids: list) -> int:
        """按 id 删原话（幻觉清理用）。链接一起删——`erase` 是唯一删入口。"""
        n = 0
        with self.connect() as con:
            for rid in ids or []:
                n += ERASE.erase(con, "raw", str(rid))
        log("info", "raw_delete", ids=len(ids or []), deleted=n)
        return n

    def raw_search(self, cid: str, query: str, since: int | None = None,
                   until: int | None = None, k: int = 3, by_time: bool = False) -> list[dict]:
        """按字找原话（`raw_msgs`）。她问"那句话"时，摘要库里没有，得回原话表。

        原话表没有向量，也不该有（它是逐句的，语义在这里没意义）：按二字组覆盖率打分
        窗口内取最像的几条。默认只看最近 30 天，避免无窗口时全表扫。

        `by_time`（12-13）：不看 query，把窗口里双方说过的话整段取出来。
        她问"今早那句到底有没有说"的时候，指代词检索不到——她要的是"那段时间我们
        说过什么"，让人自己去认，不是拿"那句"去撞字。双方各取一半：查谁由她自己看。
        """
        q = (query or "").strip()
        limit = max(1, min(int(k or 3), 20))
        if not since:
            since = int(time.time()) - 30 * 86400
        if by_time:
            return self._raw_window(cid, since, until, limit)
        grams = bigrams(q, drop_stopwords=True).split()
        if not q or not grams:
            return []
        sql = "SELECT id,qq,role,text,at,name FROM raw_msgs WHERE cid=? AND at>=?"
        params: list = [str(cid), int(since)]
        if until:
            sql += " AND at<?"
            params.append(int(until))
        sql += " ORDER BY at DESC LIMIT 3000"
        need = 2 if len(grams) >= 4 else 1
        with self.connect() as con:
            rows = con.execute(sql, params).fetchall()
        out = []
        for r in rows:
            text = str(r[3] or "")
            matched = sum(1 for g in grams if g in text)
            if matched < need:
                continue
            out.append({
                "id": f"raw:{r[0]}",
                "type": "原话",
                "judgment": " ".join(text.split())[:160],
                "created_at": r[4],
                "role": r[2],
                "name": r[5] or "",
                "qq": r[1],
                "scope": str(cid),
                "score": round(matched / len(grams), 3),
                "how": "raw",
            })
        out.sort(key=lambda x: (-(x["score"] or 0), -(x["created_at"] or 0)))
        names = self._names()
        for it in out:
            if not it.get("name"):
                it["name"] = names.get(str(it.get("qq") or ""), "")
        return out[:limit]

    def _raw_window(self, cid: str, since: int, until: int | None, limit: int) -> list[dict]:
        """按时间窗把原话整段取出来（12-13）。`raw_search` 的 by_time 分支。

        分两半取（她说的 / 他说的），各占一半额度——她问"今早那句"时想查谁由她自己看，
        程序不替她筛。按时间正序排，读起来才是对话。
        """
        sql = "SELECT id,qq,role,text,at,name FROM raw_msgs WHERE cid=? AND at>=?"
        params: list = [str(cid), int(since)]
        if until:
            sql += " AND at<?"
            params.append(int(until))
        sql += " ORDER BY at DESC LIMIT 400"
        with self.connect() as con:
            rows = con.execute(sql, params).fetchall()
        mine = sorted((r for r in rows if str(r[2]) == "bot"), key=lambda r: int(r[4] or 0))
        his = sorted((r for r in rows if str(r[2]) != "bot"), key=lambda r: int(r[4] or 0))
        per = max(1, limit // 2)

        def _sample(items, n):
            """窗口里条数多时均匀取：她在问"今早那句"，只给最后三条会漏掉早上说的那句。"""
            items = list(items)
            if len(items) <= n:
                return items
            step = len(items) / n
            return [items[int(i * step)] for i in range(n)]

        picked = _sample(mine, per) + _sample(his, per)
        if len(picked) < limit:
            used = {r[0] for r in picked}
            picked += [r for r in rows if r[0] not in used][:limit - len(picked)]
        picked.sort(key=lambda r: int(r[4] or 0))
        names = self._names()
        out = []
        for r in picked:
            text = " ".join(str(r[3] or "").split())
            if not text:
                continue
            out.append({
                "id": f"raw:{r[0]}",
                "type": "原话",
                "judgment": text[:160],
                "created_at": r[4],
                "role": r[2],
                "name": r[5] or names.get(str(r[1] or ""), ""),
                "qq": r[1],
                "scope": str(cid),
                "score": 1.0,
                "how": "raw_window",
            })
        return out


    # ---- 记一条事（B1 只在写模式下可用）----

    def remember(self, text: str, type_: str = "事件", scope: str = "public", user_qq: str = "",
                 tags: str = "", predict: str = "", s_days: float | None = None) -> str:
        """写一条记忆。`s_days` 给了就用它当寿命（梦记忆：`S0×冲击/6`），
        不给就沿用老规矩（账当场有寿命，别的等 sweep 补）。"""
        self.require_write()
        judgment = (text or "").strip()
        if not judgment:
            raise StoreError("BAD_ARGS", "text is required")
        predict = (predict or "").strip()
        is_expect = type_ in EXPECT_TYPES
        if is_expect:
            if not predict:
                raise StoreError(
                    "BAD_ARGS",
                    "type=期望 必须同时给 predict（她以为他会怎么应）——两栏缺一就算不出意外度",
                )
            type_ = "期望"
        mem_id = uuid.uuid4().hex[:16]
        now = int(time.time())
        if s_days is not None:
            s_val, s_at = float(s_days), now
        else:
            s_val, s_at = (float(strength.S0_MEMORY) if is_expect else 0.0), now if is_expect else 0
        with self.connect() as con:
            con.execute(
                "INSERT INTO memories(id,user_qq,scope,type,judgment,reasoning,tags,created_at,"
                "predict,awaiting,S,S_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                # 账一写下来就有寿命：不然等每天扫一次之前鲜度是 0（`交接-记忆-账-2026-11-30` §2.1）
                (mem_id, user_qq, scope, type_, judgment, "", tags, now, predict,
                 1 if is_expect else 0, s_val, s_at),
            )
            rowid = con.execute("SELECT rowid FROM memories WHERE id=?", (mem_id,)).fetchone()[0]
            # OR REPLACE：历史上有过"只删主表没删索引"的脏数据，rowid 复用时普通 INSERT 会撞主键
            con.execute(
                "INSERT OR REPLACE INTO memories_fts(rowid,bigrams) VALUES(?,?)",
                (rowid, bigrams(f"{judgment}  {tags}")),
            )
        log("info", "remember", id=mem_id, chars=len(judgment), type=type_, scope=scope)
        if os.getenv("MEMORYD_EMBED_ON_WRITE", "1").strip() not in ("0", "false", "no"):
            self._embed_later(mem_id, f"{judgment}  {tags}")
        return mem_id

    def _embed_later(self, row_id: str, text: str, table: str = "memories") -> None:
        """写库不等向量：embedding 失败只影响这一条按意思找，不该连累落库。

        12-06 发现 115 条新记忆没有向量——向量一直是外部调用方传进来的，v2 自己写库
        之后没人算了，于是"最近的东西"恰好是语义检索唯一翻不到的（`#516`）。
        12-17：episode 也一样——合并靠 episode 的向量，写时不补就永远合不了。
        """
        table = str(table or "memories")
        if table not in ("memories", "episodes"):
            return
        import threading

        def _run():
            try:
                import embed
                vec = embed.embed([text])
                if not vec:
                    return
                with self.connect() as con:
                    con.execute(
                        f"UPDATE {table} SET embedding=? WHERE id=?",
                        (json.dumps(vec[0]), row_id),
                    )
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_run, daemon=True).start()

    # ---- 账（期望 / 预测）----

    def expect_list(self, limit: int = 1, user_qq: str = "") -> dict:
        """还没清的账：**鲜度降序**（最近挂上的先出），低于第一道线的不返回、也不删。

        低于门槛 = 它已经是一段普通记忆了（`交接-记忆-账-2026-11-30` §2.2）。

        `user_qq` **必给**：账是"某个人欠着她的"。不给就取全库，群聊里会把 A 的期待
        端进 B 那段话的处境里，③ 的减法比错了人（think 报的那条）。所以缺了直接报错，
        不给"默认全库"这种能悄悄错过去的口子。
        """
        user_qq = str(user_qq or "").strip()
        if not user_qq:
            raise StoreError("BAD_ARGS", "user_qq is required：账按人取，不按全库取")
        now = time.time()
        with self.connect() as con:
            # 老库没有这两列（graph_ensure 启动时才加），测试库也没有：
            # 缺列就补常量 0，不报错——账的读端不该因为一次没迁移就整轮空掉。
            cols = {r[1] for r in con.execute("PRAGMA table_info(memories)")}
            want = ("id,judgment,predict,created_at,scope,user_qq,"
                    "COALESCE(S,0),COALESCE(S_at,0)")
            want += ",COALESCE(expect_at,0)" if "expect_at" in cols else ",0 AS expect_at"
            want += ",COALESCE(impact,0)" if "impact" in cols else ",0 AS impact"
            want += ",COALESCE(reasoning,'')"
            sql = (f"SELECT {want} FROM memories "
                   "WHERE type IN ('期望','期待','任务') AND active=1 AND awaiting=1 AND user_qq=?")
            rows = con.execute(sql, (user_qq,)).fetchall()
        scored = []
        for row in rows:
            fresh = strength.freshness(float(row[6] or 0), int(row[7] or 0), now)
            if fresh < strength.STAGE_DR[0]:
                continue  # 低于第一道线：不再算"在等"，但也不删
            scored.append((fresh, row))
        scored.sort(key=lambda x: (-x[0], int(x[1][3] or 0)))
        items = [
            {"id": row[0], "text": row[1], "expected": row[2], "created_at": row[3],
             "scope": row[4], "user_qq": row[5], "freshness": round(fresh, 2),
             "expect_at": int(row[8] or 0), "impact": int(row[9] or 0),
             "reasoning": row[10] or ""}
            for fresh, row in scored[: max(1, min(int(limit), 20))]
        ]
        return {"items": items, "count": len(items)}

    def awaiting_items(self, user_qq: str) -> list:
        """还挂着的未落地记忆（不按鲜度/注入门过滤）。

        取记忆内核（`surface`）的候选之一；给的是记忆本身，不是"到期提醒"。
        """
        user_qq = str(user_qq or "").strip()
        if not user_qq:
            return []
        with self.connect() as con:
            cols = {r[1] for r in con.execute("PRAGMA table_info(memories)")}
            want = ("id,user_qq,type,scope,judgment,reasoning,tags,created_at,"
                    "COALESCE(S,0),COALESCE(S_at,0)")
            want += ",COALESCE(predict,'')" if "predict" in cols else ",'' AS predict"
            want += ",COALESCE(awaiting,0)" if "awaiting" in cols else ",0 AS awaiting"
            want += ",COALESCE(expect_at,0)" if "expect_at" in cols else ",0 AS expect_at"
            want += ",COALESCE(impact,0)" if "impact" in cols else ",0 AS impact"
            rows = list(con.execute(
                f"SELECT {want} FROM memories WHERE type IN ('期望','期待','任务') AND active=1 "
                "AND COALESCE(awaiting,0)=1 AND user_qq=? ORDER BY created_at DESC",
                (user_qq,),
            ))
        out = []
        for r in rows:
            out.append({
                "id": r[0], "user_qq": r[1], "type": r[2], "scope": r[3],
                "judgment": r[4], "reasoning": r[5], "tags": r[6], "created_at": r[7],
                "S": r[8], "S_at": r[9], "predict": r[10], "awaiting": r[11],
                "expect_at": r[12], "impact": r[13], "state": "awaiting",
            })
        return out

    # `missed`（12-12）：他该来的时候没来。没有它，`#378` 四格表里"坏"那一列
    # 就没有输入——`settled` 是"他做了"，`given_up` 是"她不等了"，都不是"他失约"。
    EXPECT_OUTCOMES = ("settled", "given_up", "missed")

    def expect_close(self, mem_id: str, outcome: str, surprise: str = "",
                     actual: str = "", feeling: str = "", cid: str = "",
                     qq: str = "", summary: str = "", impact: int = 0) -> dict:
        """关一笔账：清零 `awaiting`，并留一条**经历**（不是待办）。

        幂等：这笔已经关了 → `closed:false`，不重复写 episode。
        """
        self.require_write()
        mem_id = str(mem_id or "").strip()
        outcome = str(outcome or "").strip()
        if outcome not in self.EXPECT_OUTCOMES:
            raise StoreError("BAD_ARGS", f"outcome 只能是 {'/'.join(self.EXPECT_OUTCOMES)}")
        now = int(time.time())
        with self.connect() as con:
            row = con.execute(
                "SELECT judgment, type, COALESCE(reasoning,'') FROM memories "
                "WHERE id=? AND type IN ('期望','期待','任务')",
                (mem_id,),
            ).fetchone()
            if row is None:
                raise StoreError("NOT_FOUND", f"expectation not found: {mem_id}")
            cur = con.execute(
                # 12-12：关账连 active 一起清零——账行退役，不进召回池。
                # 以前只清 awaiting，那条"我在等 X"还以 S=30、stage=0 躺在池子里 30 天，
                # 每被召回一次就是一次"想起还没等到"，那不是情绪慢，是这件事从没翻篇。
                # 事实由下面写的 episode 留着（"他失约过"），情绪不再被反复续命。
                "UPDATE memories SET awaiting=0, active=0 WHERE id=? AND awaiting=1",
                (mem_id,)
            )
            if int(cur.rowcount) == 0:
                return {"closed": False, "episode_id": ""}
            # 旧数据兼容：15:41/15:45 那两条「我等他…」曾被误标成任务；按锚点再判一次。
            # 长锚点的全文在 reasoning 前半（judgment 只截了 12 字）。
            want = str(row[2] or "").split("｜他说：", 1)[0].strip() or str(row[0] or "").strip()
            is_task = str(row[1] or "") == "任务" and _is_own_anchor(want)
            text = str(summary or "").strip() or (
                ("我说过要做：" if is_task else "我在等：") + want[:200] + "；"
                + (str(actual or "").strip()
                   or ("到了这会儿也没动静" if outcome == "missed" else "没有下文"))
            )
            ep_id = "ep-" + uuid.uuid4().hex[:16]
            scope = hybrid.scope_of(cid) or "private"
            con.execute(
                "INSERT INTO episodes(id,cid,qq,scope,start_at,end_at,turns,summary,feeling,"
                "mood,mood_tag,open_loop,status,created_at,source,impact,S,S_at,tags) "
                "VALUES(?,?,?,?,?,?,0,?,?,'','', '', 'done', ?, 'expect', ?, ?, ?, ?)",
                (ep_id, cid or "heart:self", str(qq or ""), scope, now, now, text,
                 str(feeling or text), now, int(impact or 0),
                 float(strength.s0_of_impact(impact)), now,
                 f"surprise:{surprise}" if surprise else ""),
            )
        log("info", "expect_close", id=mem_id, outcome=outcome, episode=ep_id)
        if os.getenv("MEMORYD_EMBED_ON_WRITE", "1").strip() not in ("0", "false", "no"):
            self._embed_later(ep_id, text, table="episodes")
        return {"closed": True, "episode_id": ep_id}

    # ---- 建账 ----

    def expect_open(self, user_qq: str, want: str, predict: str,
                    scope: str = "private", cid: str = "", anchor: str = "",
                    his: str = "", when_ts: int = 0, impact: int = 0) -> dict:
        """挂一笔账。

        `anchor` 是**进处境的那一点**（八到十二字，12-04 起，`#475`）：账只要说清
        "心里有点没落地的"，不要写成一句待办——写成待办，模型每轮重读一次就追一次。
        `want` 那句完整的话退到 `reasoning`，只给结算用；`his` 是开账时他那句原话，
        也塞进 `reasoning` 的后半，结算时判断"他到底做没做到"要有上下文。

        `when_ts`（12-12）：她以为他这会儿会。**不是到期即关的期限**——单过它不关账，
        只给处境一个坐标，由她自己判失没失望；挂满 24h 由 `expect.expire` 按
        given_up 清。`impact` 是这件事多重，开账那一刻定的；结算时 think 给的那个
        已经被结果污染了，倒推不出"我本来多在乎"。
        """
        self.require_write()
        user_qq = str(user_qq or "").strip()
        want = str(want or "").strip()
        predict = str(predict or "").strip()
        raw_anchor = str(anchor or "").strip()
        is_task = _is_own_anchor(raw_anchor)   # 12-20：自己的约定/打算走现有 type=任务
        anchor = raw_anchor[:12] or want[:12]
        if not user_qq:
            raise StoreError("BAD_ARGS", "user_qq is required")
        if not anchor:
            raise StoreError("BAD_ARGS", "anchor is required（她心里那一点是什么）")
        if not predict and not is_task:
            raise StoreError("BAD_ARGS", "predict is required（她以为他会怎么应）")
        kept = (want + ("｜他说：" + str(his or "").strip()[:120] if str(his or "").strip() else ""))[:400]
        now = int(time.time())
        with self.connect() as con:
            row = con.execute(
                "SELECT id FROM memories WHERE type IN ('期望','期待','任务') AND user_qq=?"
                " AND judgment=? AND awaiting=1 AND active=1 LIMIT 1",
                (user_qq, anchor),
            ).fetchone()
            if row:
                return {"id": row[0], "existing": True}
            mem_id = uuid.uuid4().hex[:16]
            # 列是老库没有的时候不写（graph_ensure 启动时才 ALTER）——测试库也没这两列
            _cols = {r[1] for r in con.execute("PRAGMA table_info(memories)")}
            _extra_c, _extra_v = [], []
            if "expect_at" in _cols:
                _extra_c.append("expect_at")
                _extra_v.append(int(when_ts or 0))
            if "impact" in _cols:
                _extra_c.append("impact")
                _extra_v.append(int(impact or 0))
            _cols_sql = ("," + ",".join(_extra_c)) if _extra_c else ""
            _q_sql = (",?" * len(_extra_c))
            con.execute(
                "INSERT INTO memories(id,user_qq,scope,type,judgment,reasoning,tags,created_at,"
                f"predict,awaiting,S,S_at{_cols_sql}) VALUES(?,?,?,?,?,?,?,?,?,1,?,?{_q_sql})",
                (mem_id, user_qq, scope, "任务" if is_task else "期望",
                 anchor, kept, "", now, predict,
                 float(strength.S0_MEMORY), now, *_extra_v),
            )
            rowid = con.execute("SELECT rowid FROM memories WHERE id=?", (mem_id,)).fetchone()[0]
            con.execute(
                "INSERT OR REPLACE INTO memories_fts(rowid,bigrams) VALUES(?,?)",
                # 12-16：他的触发句也进索引（"那来吃中饭吧"对"今天这顿 还没定几点"）
                (rowid, bigrams(f"{anchor}  {predict}  {kept}")),
            )
        # 和 remember 同一条写管线：开账也算嵌入，供语义召回/浮现
        if os.getenv("MEMORYD_EMBED_ON_WRITE", "1").strip() not in ("0", "false", "no"):
            self._embed_later(mem_id, f"{anchor}  {predict}  {kept}")
        log("info", "expect_open", id=mem_id, user=user_qq, anchor=anchor,
            type=("任务" if is_task else "期望"))
        return {"id": mem_id, "existing": False}

    # ---- 记一条见闻 / 自省（B3）----

    def see(self, text: str, feeling: str = "", mood_tag: str = "", source: str = "见闻",
            cid: str = "heart:self", at: int | None = None) -> str:
        """她"看见"的事、或她自己的日记，落成一条 episode。

        和对话 episode 同一张表、同一套召回——不新建表，否则她的经历会裂成两套。
        """
        self.require_write()
        body = (text or "").strip()
        if not body:
            raise StoreError("BAD_ARGS", "text is required")
        if source not in ("见闻", "自省", "对话"):
            raise StoreError("BAD_ARGS", f"unknown source '{source}'")
        ep_id = "ep-" + uuid.uuid4().hex[:16]
        now = int(at or time.time())
        with self.connect() as con:
            con.execute(
                "INSERT INTO episodes(id,cid,scope,start_at,end_at,turns,summary,feeling,"
                "mood,mood_tag,open_loop,status,created_at,source) "
                "VALUES(?,?,?,?,?,0,?,?, '', ?, '', 'done', ?, ?)",
                (ep_id, cid, "private", now, now, body, feeling, mood_tag, now, source),
            )
        log("info", "see", id=ep_id, source=source, chars=len(body))
        if os.getenv("MEMORYD_EMBED_ON_WRITE", "1").strip() not in ("0", "false", "no"):
            self._embed_later(ep_id, body, table="episodes")
        return ep_id

    # ---- 上报一句对话 ----

    def turn(self, cid: str, who: str, text: str) -> int:
        self.require_write()
        if not cid or not text:
            raise StoreError("BAD_ARGS", "cid and text are required")
        with self.connect() as con:
            cur = con.execute(
                "INSERT INTO raw_msgs(cid,qq,role,text,at) VALUES(?,?,?,?,?)",
                (cid, "", who, text, int(time.time())),
            )
            return int(cur.lastrowid)

    # ---- episode 的字段级写入（B2 第一刀）----
    #
    # 插件那边调这两个接口，落库通道就从"插件自己连库"换成"memoryd 写"。
    # 逻辑（判合并、判压缩、判解没解）不动：插件算完字段，这里只落。
    # 切换开关在插件侧（MEMORYD_EPISODES=1），关掉就回到老路，不用停服务。

    @staticmethod
    def _coerce(fields: dict, allowed: dict) -> dict:
        """按白名单校验列名并把值转成该列的类型。不认识的列直接报错，不猜。"""
        if not isinstance(fields, dict):
            raise StoreError("BAD_ARGS", "fields must be an object")
        unknown = sorted(k for k in fields if k not in allowed)
        if unknown:
            raise StoreError(
                "BAD_ARGS", f"unknown or read-only column(s): {', '.join(unknown)}"
            )
        out = {}
        for key, value in fields.items():
            kind = allowed[key]
            if value is None:
                out[key] = None
            elif kind == "int":
                out[key] = int(value)
            elif kind == "float":
                out[key] = float(value)
            else:
                out[key] = str(value)
        return out

    def episode_open(self, fields: dict) -> str:
        self.require_write()
        cols = self._coerce(fields or {}, EPISODE_OPEN_COLUMNS)
        if not cols:
            raise StoreError("BAD_ARGS", "fields is required")
        now = int(time.time())
        cols.setdefault("id", "ep-" + uuid.uuid4().hex[:16])
        cols.setdefault("cid", "heart:self")
        cols.setdefault("scope", "private")
        cols.setdefault("created_at", now)
        cols.setdefault("start_at", now)
        cols.setdefault("end_at", cols["start_at"])
        cols.setdefault("status", "done")
        cols.setdefault("source", "对话")
        names = ",".join(cols)
        marks = ",".join("?" * len(cols))
        try:
            with self.connect() as con:
                con.execute(
                    f"INSERT INTO episodes({names}) VALUES({marks})", tuple(cols.values())
                )
        except sqlite3.IntegrityError as exc:
            # 主键撞了：说明插件算了同一个 id 又开一次。报出去，不静默覆盖。
            raise StoreError("DUPLICATE", f"episode id already exists: {cols['id']}") from exc
        log("info", "episode_open", id=cols["id"], cid=cols.get("cid"), cols=len(cols))
        text = str(cols.get("summary") or "").strip() or str(cols.get("feeling") or "").strip()
        if text and os.getenv("MEMORYD_EMBED_ON_WRITE", "1").strip() not in ("0", "false", "no"):
            self._embed_later(cols["id"], text, table="episodes")
        return cols["id"]

    # ---- 被想起的强化（单一写者；id 混着记忆和经历）----

    def reinforce(self, ids: list) -> dict:
        """这一轮真正递到她眼前的记忆/经历；S 按 FSRS 推一格。

        调用方（v2 的 turn）只传本轮 surfaced + recall 册子里的 id；
        memoryd 不认识"哪些算想起"，只负责一个事务里把能找到的更新掉。
        """
        self.require_write()
        with self.connect() as con:
            return REINFORCE.run(con, ids)

    # ---- 原话的清理（从插件搬过来：raw_msgs 的最后一个直写者）----
    # 只留 N 天的原话。放在 memoryd 而不是插件，是为了**以后加条件只改一处**——
    # 比如"被账/记录指着的原话不删"（锚点要活过 30 天，`ops.db #337`）。

    def raw_prune(self, days: int = 30) -> int:
        self.require_write()
        cutoff = int(time.time()) - int(days) * 86400
        with self.connect() as con:
            ids = [r[0] for r in con.execute("SELECT id FROM raw_msgs WHERE at < ?", (cutoff,))]
            n = ERASE.erase_many(con, "raw", ids)   # 原话和它的边一起走
        log("info", "raw_prune", days=days, deleted=n)
        return n

    # ---- 注入去重的小状态（解钩子第 2 步的前置，`ops.db #200`）----
    #
    # 为什么进这里而不是留在 v2_state.json：
    # 那份 json 是**整份读改写**。现在注入写 `lastinj`、回合结束 pop 它，
    # 两件事都在插件进程里，所以没出事。但解钩子第 2 步就是让网关算注入、
    # 门记账——两个进程各拿一份旧 json 改名写回，后写的直接抹掉先写的，
    # 抹掉的后果是"记忆强度没涨"，而且不报错（`ops.db #179` 就是这么来的）。
    #
    # 这里只做 KV：key 叫什么、值是什么样的 JSON、多久算过期，全由插件决定。
    # memoryd 不解释 lastinj 的语义 —— 和 episode_open 同一条规矩：
    # 一旦它开始解释，同一套判断就有了两个实现。
    GATE_KEEP_S = 7 * 86400  # 兜底清理：7 天没碰过的 key 直接扔，防表无限长

    def _gate_ensure(self, con) -> None:
        con.execute(
            "CREATE TABLE IF NOT EXISTS gate_state("
            "key TEXT PRIMARY KEY, val TEXT NOT NULL, at INTEGER NOT NULL)"
        )

    # ---- 记忆的生死（从插件搬过来，`ops.db #344`：单一写者收尾）----

    def mem_retire(self, ids: list) -> int:
        """软删除：标记无用但留着，30 天后才真删。"""
        keep = [str(i) for i in (ids or []) if i]
        if not keep:
            return 0
        now = int(time.time())
        n = 0
        with self.connect() as con:
            for mem_id in keep:
                cur = con.execute(
                    "UPDATE memories SET active=0, retired_at=? WHERE id=? AND active=1",
                    (now, mem_id),
                )
                n += int(cur.rowcount)
        log("info", "mem_retire", ids=len(keep), retired=n)
        return n

    def mem_restore(self, mem_id: str) -> bool:
        with self.connect() as con:
            cur = con.execute(
                "UPDATE memories SET active=1, S=?, S_at=?, retired_at=0 "
                "WHERE id=? AND active=0",
                (float(strength.S0_MEMORY), int(time.time()), str(mem_id)),
            )
        return int(cur.rowcount) > 0

    def _mem_purge_one(self, con, mem_id: str) -> bool:
        return ERASE.erase(con, "memory", mem_id) > 0

    def mem_delete(self, mem_id: str) -> bool:
        with self.connect() as con:
            ok = self._mem_purge_one(con, str(mem_id))
        log("info", "mem_delete", id=mem_id, deleted=ok)
        return ok

    def mem_purge(self, days: int = 30) -> int:
        """把软删除超过 N 天的真删（索引、连边一起）。"""
        cutoff = int(time.time()) - int(days) * 86400
        with self.connect() as con:
            rows = con.execute(
                "SELECT id FROM memories WHERE active=0 AND retired_at>0 AND retired_at<?",
                (cutoff,),
            ).fetchall()
            n = 0
            for (mem_id,) in rows:
                if self._mem_purge_one(con, mem_id):
                    n += 1
        log("info", "mem_purge", days=days, deleted=n)
        return n

    # ---- 实体（同上：插件不再直接写这张表）----

    def entity_upsert(self, eid: str, kind: str, name: str, summary: str = "",
                      embedding: str | None = None) -> str:
        """eid 由调用方算好传进来（person/group 是号码，concept 是 uuid5）。

        被提到一次 = 强化一次：`S` 按 `strength.recall` 涨，和记忆召回同一条公式。
        不再维护"累计提及次数"（那个量既不会掉也不代表熟度，见 `ops.db #357`）。
        """
        now = int(time.time())
        with self.connect() as con:
            row = con.execute("SELECT COALESCE(S,0),COALESCE(S_at,0) FROM entities WHERE id=?",
                              (eid,)).fetchone()
            if row:
                s_new, s_at_new = strength.recall(
                    float(row[0] or 0) or float(strength.S0_MEMORY),
                    int(row[1] or 0) or now, now,
                )
                con.execute(
                    "UPDATE entities SET S=?,S_at=?,updated_at=?,"
                    "summary=CASE WHEN ?<>'' THEN ? ELSE summary END,"
                    "summary_at=CASE WHEN ?<>'' THEN ? ELSE summary_at END,"
                    "embedding=COALESCE(?,embedding) WHERE id=?",
                    (s_new, s_at_new, now, summary, summary, summary, now,
                     embedding, eid),
                )
            else:
                con.execute(
                    "INSERT INTO entities(id,kind,name,summary,summary_at,"
                    "S,S_at,embedding,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (eid, kind, name, summary, now if summary else 0,
                     float(strength.S0_MEMORY), now, embedding, now, now),
                )
        return eid

    def entity_set(self, eid: str, summary: str | None = None,
                   embedding: str | None = None, pending: str | None = None,
                   mirror_text: str | None = None) -> bool:
        """改一个节点。`mirror_text` 是"我猜他怎么看我"的那一句（12-01 起整句存，
        `#444`：按单条消息挪数值是错的，只能夜里回顾时整句重写）。"""
        sets, vals = [], []
        now = int(time.time())
        if summary is not None:
            sets += ["summary=?", "summary_at=?", "updated_at=?"]
            vals += [summary[:600], now, now]
        if embedding is not None:
            sets.append("embedding=?")
            vals.append(embedding)
        if pending is not None:
            sets.append("pending_merge=?")
            vals.append(pending)
        if mirror_text is not None:
            sets += ["mirror_text=?", "mirror_at=?", "updated_at=?"]
            vals += [str(mirror_text)[:200], now, now]
        if not sets:
            return False
        vals.append(str(eid))
        with self.connect() as con:
            cur = con.execute(f"UPDATE entities SET {','.join(sets)} WHERE id=?", tuple(vals))
        return int(cur.rowcount) > 0

    def entity_merge(self, keep_id: str, drop_ids: list, summary: str = "") -> int:
        """连边搬到存活节点、重写摘要、旧节点删除。"""
        keep_id = str(keep_id or "")
        drops = [str(x) for x in (drop_ids or []) if x and str(x) != keep_id]
        if not keep_id or not drops:
            return 0
        now = int(time.time())
        n = 0
        with self.connect() as con:
            for did in drops:
                ERASE.relink(con, "entity", did, keep_id)  # 边先改指存活的那个
                ERASE.erase(con, "entity", did)            # 再删节点（此时它已经没边了）
                n += 1
            con.execute(
                "UPDATE entities SET summary=CASE WHEN ?<>'' THEN ? ELSE summary END,"
                "summary_at=?,updated_at=?,pending_merge='' WHERE id=?",
                (summary, summary, now, now, keep_id),
            )
        log("info", "entity_merge", keep=keep_id, dropped=n)
        return n

    # ---- 连边（记忆 → 人物/群/概念）----
    # 一次提炼会带出一批边（一条记忆挂 1~3 个实体），所以接口是批量的：
    # 一次问一次答，别为 10 条边开 10 个连接。

    def mem_link(self, links: list) -> int:
        """把若干条记忆挂到实体上。同一对重复连不翻倍（边的 `at` 记首次）。"""
        self.require_write()
        now = int(time.time())
        edges = [
            ("memory", item.get("mem_id"), "entity", eid)
            for item in (links or [])
            for eid in (item.get("entities") or [])
        ]
        if not edges:
            raise StoreError("BAD_ARGS", "links is required")
        with self.connect() as con:
            rows = LINKS.add_many(con, edges, now)
        log("info", "mem_link", rows=rows, mems=len({e[1] for e in edges}))
        return rows

    def graph_ensure(self) -> None:
        """建图和节点强度的列。启动时跑一次，幂等。"""
        if not self.write:
            return
        with self.connect() as con:
            LINKS.ensure(con)
            mcols = {r[1] for r in con.execute("PRAGMA table_info(memories)")}
            for col, decl in (
                ("predict", "TEXT DEFAULT ''"),
                ("awaiting", "INTEGER DEFAULT 0"),
                # 12-12：账的两个新字段。`expect_at` 是"我猜他这会儿会"的软坐标（不单按它
                # 关账；挂满 24h 由 expect.expire 按 given_up 清）；`impact` 是这件事多重，
                # 开账那一刻定的。结算时 think 给的那个已经被结果污染了，不能当"我本来多在乎"。
                ("expect_at", "INTEGER DEFAULT 0"),
                ("impact", "INTEGER DEFAULT 0"),
            ):
                if col not in mcols:
                    con.execute(f"ALTER TABLE memories ADD COLUMN {col} {decl}")
            if "due_at" in mcols:
                # 只为"过期按落空结"存在过，那个机制取消了；全库 0 行，空迁移
                try:
                    con.execute("ALTER TABLE memories DROP COLUMN due_at")
                except Exception as exc:  # noqa: BLE001
                    log("warn", "drop due_at 失败", error=type(exc).__name__)
            ecols = {r[1] for r in con.execute("PRAGMA table_info(episodes)")}
            if "tags" not in ecols:
                con.execute("ALTER TABLE episodes ADD COLUMN tags TEXT DEFAULT ''")
            # 镜像的两个原始读数（`#407`）：答案是 yes/diverted/nothing，等了多久是分钟。
            # 只存原值不存比例——比例是挪镜像时的事，不是这一行的语义。
            for col, decl in (("answered", "TEXT DEFAULT ''"), ("waited_min", "INTEGER DEFAULT 0")):
                if col not in ecols:
                    con.execute(f"ALTER TABLE episodes ADD COLUMN {col} {decl}")
            cols = {r[1] for r in con.execute("PRAGMA table_info(entities)")}
            # 镜像只存一句原话 + 什么时候想的（数值列 mirror 12-17 已删出代码）
            for col, decl in (("S", "REAL DEFAULT 0"), ("S_at", "INTEGER DEFAULT 0"),
                              ("mirror_text", "TEXT DEFAULT ''"),
                              ("mirror_at", "INTEGER DEFAULT 0")):
                if col not in cols:
                    con.execute(f"ALTER TABLE entities ADD COLUMN {col} {decl}")
            con.execute(
                "UPDATE entities SET S=? ,S_at=COALESCE(NULLIF(S_at,0),updated_at,created_at) "
                "WHERE COALESCE(S,0)=0",
                (float(strength.S0_MEMORY),),
            )
            # 原话的发言人名字（群里多人）：只给渲染用，不参与任何判定（`#437`）
            rcols = {r[1] for r in con.execute("PRAGMA table_info(raw_msgs)")}
            if "name" not in rcols:
                con.execute("ALTER TABLE raw_msgs ADD COLUMN name TEXT DEFAULT ''")

    def links_neighbors(self, kind: str, node_id: str, limit: int = 50) -> dict:
        """一跳的邻居，按节点强度排序（强度口径在 `nodes.py`）。"""
        if not kind or not node_id:
            raise StoreError("BAD_ARGS", "kind and id are required")
        now = int(time.time())
        with self.connect() as con:
            items = LINKS.neighbors(con, kind, node_id, limit=max(1, min(int(limit), 200)))
            for it in items:
                it["strength"] = round(nodes.strength_of(con, it["kind"], it["id"], now), 3)
        items.sort(key=lambda x: -x["strength"])
        return {"items": items}

    # ---- 原话入库（顺手连上"谁说的"）----

    def raw_add(self, cid: str, qq: str, role: str, text: str, name: str = "") -> dict:
        """存一句原话，并连上发送者——**只连已经存在的 person**，不为路人建实体。

        `raw_msgs.qq` 本来就记着是谁；以后想把缺的边补上，一条 SQL 从这张表生成即可（幂等）。
        """
        self.require_write()
        cid, text = str(cid or ""), str(text or "")
        if not cid or not text:
            raise StoreError("BAD_ARGS", "cid and text are required")
        qq = str(qq or "")
        now = int(time.time())
        with self.connect() as con:
            cur = con.execute(
                "INSERT INTO raw_msgs(cid,qq,role,text,at,name) VALUES(?,?,?,?,?,?)",
                (cid, qq, str(role or "user"), text[:2000], now, str(name or "")[:40]),
            )
            raw_id = int(cur.lastrowid)
            linked = 0
            if qq:
                row = con.execute(
                    "SELECT id FROM entities WHERE kind='person' AND name=? LIMIT 1", (qq,)
                ).fetchone()
                if row:
                    linked = LINKS.add(con, "raw", raw_id, "entity", row[0], now)
        return {"id": raw_id, "linked": linked}

    def gate_put(self, key: str, val: str, ttl_s: int = 0) -> int:
        """写一个 key（覆盖）。ttl_s>0 时顺手清掉比它更老的 key。"""
        self.require_write()
        key = str(key or "").strip()
        if not key:
            raise StoreError("BAD_ARGS", "key is required")
        if not isinstance(val, str):
            raise StoreError("BAD_ARGS", "val must be a string")
        now = int(time.time())
        keep = int(ttl_s) if int(ttl_s or 0) > 0 else self.GATE_KEEP_S
        with self.connect() as con:
            self._gate_ensure(con)
            con.execute(
                "INSERT INTO gate_state(key,val,at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET val=excluded.val, at=excluded.at",
                (key, val, now),
            )
            dropped = int(con.execute("DELETE FROM gate_state WHERE at<?", (now - keep,)).rowcount)
        log("info", "gate_put", key=key, chars=len(val), pruned=dropped)
        return len(val)

    def gate_get(self, key: str) -> str | None:
        """读一个 key，不删。表还没建（第一次用之前）就当没有。"""
        key = str(key or "").strip()
        if not key:
            raise StoreError("BAD_ARGS", "key is required")
        with self.connect() as con:
            try:
                row = con.execute("SELECT val FROM gate_state WHERE key=?", (key,)).fetchone()
            except sqlite3.DatabaseError:
                return None
        return row[0] if row else None
