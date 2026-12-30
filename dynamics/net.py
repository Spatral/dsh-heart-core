"""net 的写法 → 一个符号。

老 think 的 `<记>.net` 写 "+"/"-"/"0"；合思 felt 也统一写这一套。
这里收下历史写法和模型可能写歪的说法，下游不各自比字符串。

| 输入 | net_sign | canon |
|---|---|---|
| + / 1 / +1 / 正 / 偏好 / 好 | 1 | "+" |
| - / -1 / 负 / 偏坏 / 坏 | -1 | "-" |
| 0 / 零 / 没起伏 / 平 / none / no | 0 | "0" |
| 认不出 | 0 | ""（由调用方给 default） |
"""
from __future__ import annotations

_ALIAS = {
    "+": 1, "1": 1, "+1": 1, "＋": 1, "＋1": 1, "正": 1, "positive": 1, "偏好": 1, "好": 1,
    "-": -1, "-1": -1, "－": -1, "－1": -1, "−": -1, "−1": -1, "—": -1, "负": -1,
    "negative": -1, "偏坏": -1, "坏": -1,
    "0": 0, "0.0": 0, "零": 0, "none": 0, "no": 0, "没起伏": 0, "平": 0,
}
_CANON = {1: "+", -1: "-", 0: "0"}


def net_sign(net) -> int:
    """任何一种 net 写法 → +1 / -1 / 0；认不出按 0。"""
    return _ALIAS.get(str(net or "").strip().lower(), 0)


def canon(net, default: str = "") -> str:
    """任何一种 net 写法 → 规范的 "+"/"-"/"0"；认不出给 default。"""
    s = str(net or "").strip().lower()
    if s not in _ALIAS:
        return default
    return _CANON[_ALIAS[s]]
