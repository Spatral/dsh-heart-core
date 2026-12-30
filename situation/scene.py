"""【这会儿的样子】——她此刻身上和周围是什么样。

为什么单独一块：`【刚才】`十条之外，人还**一直感觉得到**手是不是绑着、眼睛蒙没蒙、
在哪儿、穿没穿。那不是记忆，是本体感觉——语言模型没有，只能由她自己写一句，下一轮读回来。

谁写：**她自己**（think 的 `<记>.scene`），每轮一句，四十字以内。规则只做两件事：
  ① 他明确说了"解开/取下来/松开"，而她这轮写「没变」→ **清空**（宁可没有，不给错的）
  ② 散场信号（洗澡/睡了/晚安）→ 清空
「错的状态」比「没有状态」糟——她会照着错的演。
"""
import json
import os
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
STATE = os.getenv("V2_SCENE_STATE", os.path.join(V2, "state", "scene.json"))

KEEP_S = 45 * 60          # 四十五分钟没有新内容就淡出
NOT_CHANGED = "没变"
CAP = 60

# 他明确解开了什么（保险用：只在这些词出现、而她还写"没变"时清空）
RELEASE = re.compile(r"解开|松开|松了|取下来|摘了|揭开|放开了|放开吧")
# 散场信号：她说了这些，就说明这一场结束
SCENE_END = re.compile(r"去洗|洗澡|洗个澡|睡了|去睡|晚安|睡觉了|收拾一下|不早了")

_EMPTY = {"", "无", "没有", "none", "-"}


def load(path: str | None = None) -> dict:
    try:
        with open(path or STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data: dict, path: str | None = None) -> dict:
    p = path or STATE
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, p)
    return data


def block(cid: str, data: dict, now: float | None = None) -> str:
    """处境里那一块。没有 / 过期就不出。"""
    now = time.time() if now is None else float(now)
    rec = (data or {}).get(str(cid)) or {}
    text = str(rec.get("text") or "").strip()
    if not text:
        return ""
    if now - float(rec.get("at") or 0) > KEEP_S:
        return ""
    return "【这会儿的样子】\n  " + text


def update(cid: str, scene: str, his_text: str = "", her_text: str = "",
           data: dict | None = None, now: float | None = None) -> dict:
    """一轮结束后写回。返回新的 data（调用方负责 save）。

    scene 是她这轮写的：新状态 / 「没变」/ 空。
    """
    now = time.time() if now is None else float(now)
    data = dict(data) if data is not None else load()
    cid = str(cid)
    rec = dict(data.get(cid) or {})
    text = str(scene or "").strip()

    # 散场：这一场结束了，状态不留
    if SCENE_END.search(str(her_text or "")):
        data.pop(cid, None)
        return data

    # 他说解开了，她还说"没变" → 清空，等她自己重写（不给错的状态）
    if text == NOT_CHANGED and RELEASE.search(str(his_text or "")):
        data.pop(cid, None)
        return data

    if text == NOT_CHANGED:
        if rec.get("text"):
            rec["at"] = now                    # 沿用原文，只刷新时间
            data[cid] = rec
        return data

    if text and text.lower() not in _EMPTY:
        rec = {"text": text[:CAP], "at": now,
               "start_at": float(rec.get("start_at") or now)}
        data[cid] = rec
        return data

    # 她这轮没写：不动已有状态（不清、不刷新），让 TTL 自己走
    return data


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--cid", required=True)
    a = ap.parse_args()
    data = load()
    print(json.dumps((data or {}).get(a.cid) or {}, ensure_ascii=False, indent=2))
    print(block(a.cid, data) or "（不出现）")


if __name__ == "__main__":
    main()
