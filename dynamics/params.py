"""可调参数的唯一入口。

先读 `v2/params.json`；文件不在、键不在、值坏了 —— 全部退回调用方给的默认值。
**默认值就是模块里原来那个常量**，所以「没有 params.json」时行为和接入之前逐字相同。

用法（模块顶层，导入时算一次）：

    import params
    HALF_LIFE_FAST = params.num("mood.fast_h", 6.0) * 3600.0

为什么在导入时算：这些值都是每轮要用的常量，改成每轮读文件是多余开销；
改完参数重启 v2 进程（面板上有按钮）即可生效。

文件形状（键是 `组.名`，值是数）：

    {"mood.fast_h": 6, "mood.slow_d": 7, "body.render_at": 55,
     "body.fatigue_at": 60, "bond.per_impact": 0.1, "expect.roll_p": 0.15}
"""
from __future__ import annotations

import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # $HEART_ROOT/v2
PATH = os.getenv("V2_PARAMS", os.path.join(_ROOT, "params.json"))

_cache: dict | None = None


def all() -> dict:
    """整份参数（读失败就是空字典，不抛）。"""
    global _cache
    if _cache is not None:
        return _cache
    try:
        with open(PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        _cache = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        _cache = {}
    return _cache


def reload() -> dict:
    global _cache
    _cache = None
    return all()


def num(key: str, default: float) -> float:
    """取一个数；不是数的退回默认值。"""
    v = all().get(key, default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(default)
    if f != f or f in (float("inf"), float("-inf")):   # NaN / inf
        return float(default)
    return f


def text(key: str, default: str) -> str:
    """取一个字符串；空串/非字符串退回默认值。"""
    v = all().get(key, default)
    if not isinstance(v, str):
        return str(default)
    v = v.strip()
    return v or str(default)


def raw() -> dict:
    """原样的文件内容（面板显示"哪些是覆盖过的"用）。"""
    return dict(all())
