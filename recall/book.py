"""回忆册：一轮一册（12-15，#605）。

装这一轮她真正想起的东西：场（哪天、几轮、一句概括）和翻出来的原话。
- 最多 3 条、单条 120 字；被用过的排在前面、留着。
- 只装发生过的事，不装账（账是愿望，不是事实）。
- 没被用到的写回不涨：`mark_used()` 只有最后说出口的话里真出现了才算。

这里不查库、不连模型，纯数据结构。
"""
from __future__ import annotations

import time

import bigrams

MAX_ITEMS = 3
MAX_CHARS = 120
MAX_QUOTES = 3


def _line(text: str, limit: int = MAX_CHARS) -> str:
    text = " ".join(str(text or "").split())
    return text[:limit - 1] + "…" if len(text) > limit else text


def _when(at: float) -> str:
    if not at:
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(float(at)))


class Book:
    def __init__(self):
        self.items: list[dict] = []

    # ---- 写 ----

    def _find(self, key: str):
        for it in self.items:
            if it.get("key") == key:
                return it
        return None

    def _trim(self):
        while len(self.items) > MAX_ITEMS:
            # 先淘汰没被用过的、最旧的；都被用过才动最旧的
            unused = [i for i, it in enumerate(self.items) if not it.get("used")]
            idx = unused[0] if unused else 0
            self.items.pop(idx)

    def _put(self, item: dict):
        old = self._find(item["key"])
        if old is not None:
            old.update(item)
            return old
        self.items.append(item)
        self._trim()
        return item

    def add_scene(self, scene: dict, row: dict | None = None) -> dict:
        """加一场：时间、几轮、摘要（`scene_row` 那一行的内容）。"""
        row = row or {}
        key = "scene:" + str(scene.get("id") or "")
        item = {
            "key": key,
            "kind": "scene",
            "scene_id": str(scene.get("id") or ""),
            "when": row.get("when") or "",
            "turns": int(scene.get("turns") or 0),
            "summary": _line(row.get("judgment") or scene.get("summary") or "", 80),
            "feeling": _line(scene.get("feeling") or "", 60),
            "start_at": int(scene.get("start_at") or 0),
            "end_at": int(scene.get("end_at") or 0),
            "quotes": [],
            "used": False,
        }
        return self._put(item)

    def add_detail(self, key: str, quotes: list[dict], feeling: str = "") -> dict | None:
        """翻到的细节挂回那一场。`quotes` 是 [{who, text, at}]。"""
        item = self._find(key)
        if item is None:
            return None
        seen = {str(q.get("text") or "")[:24] for q in item.get("quotes") or []}
        for q in quotes or []:
            tx = _line(q.get("text") or "", 60)
            if not tx or tx[:24] in seen:
                continue
            item.setdefault("quotes", []).append({"who": q.get("who") or "他",
                                                  "text": tx, "at": q.get("at") or 0})
            seen.add(tx[:24])
            if len(item["quotes"]) >= MAX_QUOTES:
                break
        if feeling:
            item["feeling"] = _line(feeling, 60)
        item["used"] = True          # 她特意要过这一场的细节，按"用过的"排前面
        return item

    def add_memory(self, item: dict, origin: str = "") -> dict:
        """没有场可落时的一条独立记忆（梦/事件等）。`origin` 是群聊里的来源标记。"""
        mid = str(item.get("id") or "")
        rec = {
            "key": "mem:" + mid,
            "kind": "memory",
            "scene_id": "",
            "when": _when(item.get("created_at") or 0),
            "turns": 0,
            "summary": "",
            "text": _line(item.get("judgment") or "", MAX_CHARS),
            "feeling": "",
            "quotes": [],
            "used": False,
            "origin": str(origin or ""),
        }
        return self._put(rec)

    def add_concern(self, item: dict) -> dict:
        """加一条“约定片”：先只想起哪时有件约定，细节由她再要。"""
        mid = str(item.get("id") or "")
        rec = {
            "key": "concern:" + mid,
            "kind": "concern",
            "concern_id": mid,
            "when": _when(item.get("expect_at") or item.get("created_at") or 0),
            "text": _line(item.get("text") or item.get("judgment") or "", MAX_CHARS),
            "expected": _line(item.get("expected") or item.get("predict") or "", 60),
            "reasoning": _line(item.get("reasoning") or "", 180),
            "used": False,
        }
        return self._put(rec)

    def last_concern(self) -> dict | None:
        for it in reversed(self.items):
            if it.get("kind") == "concern":
                return it
        return None

    def last_scene(self) -> dict | None:
        for it in reversed(self.items):
            if it.get("kind") == "scene":
                return it
        return None

    # ---- 用 ----

    def line_of(self, it: dict) -> str:
        if it.get("kind") == "scene":
            head = ""
            if it.get("when"):
                head = f"（{it['when']}，{it.get('turns') or 0} 轮）"
            summary = it.get("summary") or ""
            qs = it.get("quotes") or []
            tail = ""
            if qs:
                tail = "；" + " ".join(
                    f"{q.get('who') or '他'}：{q.get('text') or ''}" for q in qs)
            feel = f"（当时：{it['feeling']}）" if it.get("feeling") and len(
                head + summary + tail) < 70 else ""
            closed = str(it.get("closed_note") or "").strip()
            if closed:
                tail += f"；后来已了结：{closed[:60]}"
            return _line(head + summary + feel + tail)
        if it.get("kind") == "memory":
            bits = [x for x in (it.get("when"), it.get("origin")) if x]
            head = f"（{'，'.join(bits)}）" if bits else ""
            return _line(head + (it.get("text") or ""))
        if it.get("kind") == "concern":
            bits = [x for x in (it.get("when"), "约定") if x]
            head = f"（{'，'.join(bits)}）" if bits else ""
            guess = f"｜我猜他会：{it['expected']}" if it.get("expected") else ""
            return _line(head + (it.get("text") or "") + guess)
        return _line(it.get("text") or "")

    def render(self) -> str:
        if not self.items:
            return ""
        return "【我这会儿想起来的】\n" + "\n".join("· " + self.line_of(it) for it in self.items)

    def mark_used(self, say: str) -> list[str]:
        """说出口的话里真出现了这本册子的内容，才算"用到了"。"""
        qg = set(bigrams.bigrams(say or "", drop_stopwords=True).split())
        if not qg:
            return []
        used = []
        for it in self.items:
            sg = set(bigrams.bigrams(self.line_of(it), drop_stopwords=False).split())
            if len(qg & sg) >= 2:
                it["used"] = True
                used.append(it.get("key") or "")
        return used

    def snapshot(self) -> list[dict]:
        return [{"key": it.get("key"), "used": bool(it.get("used")),
                 "kind": it.get("kind")} for it in self.items]

    def node_ids(self) -> list[str]:
        """册子里这一轮翻到的记忆/经历 id（给强化用；说没说出口都算想起）。"""
        out, seen = [], set()
        for it in self.items:
            kind = it.get("kind")
            if kind == "scene":
                mid = str(it.get("scene_id") or "")
            elif kind == "memory":
                key = str(it.get("key") or "")
                mid = key[4:] if key.startswith("mem:") else ""
            elif kind == "concern":
                mid = str(it.get("concern_id") or "")
            else:
                mid = ""
            if mid and mid not in seen:
                seen.add(mid)
                out.append(mid)
        return out
