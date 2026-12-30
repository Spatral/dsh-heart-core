"""了结记录：她说“不追究了/不等了”时，哪怕没有 open 账，也留一条后来查得到的记忆。

不是新表：就是 `memories` 里 `type="了结"` 的普通记忆行。旧的 episode 不改；
旧场以后被回忆到时，由 `find()` 找出同题更新的了结记录附在上面。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
_MEM = os.path.join(V2, "memory")
if _MEM not in sys.path:
    sys.path.append(_MEM)
import hybrid  # noqa: E402

TYPE = "了结"
_PHRASE = {
    "given_up": "我不再追究了，这件事到此为止",
    "missed": "到了也没动静，我不再等了",
    "settled": "这件事已经落了地",
}


def record(mem, cid: str, who: str, anchor: str, outcome: str) -> dict:
    """落一条了结记忆。返回 memoryd 的 remember 回执；空了就是没落成。"""
    anchor = " ".join(str(anchor or "").split())[:60]
    if not anchor or mem is None:
        return {}
    phrase = _PHRASE.get(str(outcome or "").strip(), "这件事已经了结")
    text = f"{phrase}：「{anchor}」"
    try:
        return mem.call(
            "remember", text=text, type=TYPE,
            scope=hybrid.scope_of(str(cid or "")) or "private",
            user_qq=str(who or ""), tags=TYPE,
        ) or {}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def find(mem, query: str, who: str = "", after: int = 0, k: int = 10) -> str:
    """找同题、比旧场更新的了结记录；只用来给旧场添一句“后来已了结”。

    在 memoryd 里先按 `type=了结` 收窄，再按相关度取前 k：普通事件再多也占不掉
    候选位（12-19 真库：旧场摘要查询时了结排在 14–21，原来的 top-10 找不到）。
    """
    q = " ".join(str(query or "").split())
    if mem is None or not q or not str(who or "").strip():
        return ""
    args = {"query": q, "k": int(k), "user_qq": str(who), "type": TYPE}
    if after:
        args["since"] = int(after)
    try:
        got = mem.call("recall", **args) or {}
    except Exception:  # noqa: BLE001
        return ""
    items = got.get("items") if isinstance(got, dict) else []
    for it in items or []:
        if str(it.get("type") or "") != TYPE:
            continue
        if after and int(it.get("created_at") or 0) < int(after):
            continue
        text = " ".join(str(it.get("judgment") or "").split())
        if text:
            return text[:120]
    return ""
