"""镜像（mirror）：**我猜对方怎么看我、对方接下来会怎么对我**。

它是一句话，不是一个数（`#444`）。

12-01 之前它是个 0~1 的数，按单条消息的 `answered`/`waited_min` 挪——结果是把
"我猜"做成了"他答我的成功率"，几句绕开就把她压到"他觉得我麻烦"。停用之后改成：

    平时只读、只注入；**每天夜里做完梦，整句重写**（`dream/`，`#445`）。

写者在记忆侧（`entities.mirror_text` + `mirror_at`），这里只读、只渲染。
数值列 `entities.mirror` 留着不用（12-01 之前的数据，万一要回看）。

低分辨率是健康的（Kenny & DePaulo：元知觉准确性只中等；Taylor & Brown：积极错觉适应良好），
所以不给精确读数、不给百分比，也不拆成维度——一句就是全部。

定义在 `自我三层-位置镜像自传-2026-11-21.md:26`；`方案-语言化链路` §5.4 有一句警告：
「别叫它"他愿不愿听"——那是它在说话这个场景的读数；也别叫它"他在她心里值几分"——主语反了」。
"""
import os
import sqlite3
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(V2, "memory"))

DB = os.getenv("MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))
TZ = ZoneInfo(os.getenv("WAKE_TZ", "Asia/Shanghai"))

HEAD = "【我猜对方怎么看我】"


def read(who: str, now: float | None = None) -> dict:
    """读那一句。没写过 → {}（不是 0.5，也不是默认句：没有就是没有）。"""
    qq = str(who or "").strip()
    if not qq:
        return {}
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                "SELECT mirror_text, mirror_at FROM entities "
                "WHERE kind='person' AND (name=? OR id=?) LIMIT 1",
                (qq, f"ent:person:{qq}"),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    text = str(row["mirror_text"] or "").strip()
    if not text:
        return {}
    return {"text": text, "at": int(row["mirror_at"] or 0)}


def _age(at: int, now: float) -> str:
    """那句是哪天想的。就在今天 → 不标；不然标一句，免得她把旧猜当成刚想的。"""
    if not at:
        return ""
    try:
        day = datetime.fromtimestamp(int(at), TZ).date()
        today = datetime.fromtimestamp(float(now), TZ).date()
    except (OSError, ValueError, OverflowError):
        return ""
    days = (today - day).days
    if days <= 0:
        return ""
    if days == 1:
        return "（昨天夜里想的）"
    return f"（{days} 天前想的）"


def block(who: str, now: float | None = None, label: str = "") -> str:
    """处境里那一块。没写过就是空串——不编一句出来。

    `label` 给了就把标题里的「对方」换成具体的人（群聊里 who 是当前说话人，
    不写名字的话「他」会被读成用户或别的群友）。
    """
    item = read(who, now)
    if not item:
        return ""
    now = time.time() if now is None else float(now)
    head = f"【我猜{label}怎么看我】" if label else HEAD
    return "\n".join([head, f"  {item['text']}{_age(item['at'], now)}"])


def main():
    import argparse

    ap = argparse.ArgumentParser(description="看一眼镜像（只读）")
    ap.add_argument("--who", default="YOUR_OWNER_QQ")
    args = ap.parse_args()
    print(block(args.who) or "（还没写过）")


if __name__ == "__main__":
    main()
