"""两个通道共用的模型调用外壳：预算、超时、重试。

appraise（潜意识）和 speech（意识）都从这里过，所以两边的超时行为
不会漂。`t0` 是整轮的起点，两个通道共用一份 `BUDGET_S`——不能各自
吃满 75 秒，插件那边只等 120 秒。
"""
from __future__ import annotations

import inspect
import os
import time

BUDGET_S = float(os.getenv("V2_MERGE_BUDGET", "75"))     # 整轮上限
CALL_TIMEOUT_S = float(os.getenv("V2_CHAT_TIMEOUT", "60"))  # 单次模型调用上限
# 12-19：预算里剩不到 5 秒就不再开一次新调用；超时后剩余预算 >=10 秒才重试一次。
MIN_CALL_S = float(os.getenv("V2_MIN_CALL_S", "5"))
RETRY_MIN_S = float(os.getenv("V2_RETRY_MIN_S", "10"))

# 两个通道的 system 尾巴：只讲边界，不出现动作词。
CHANNEL_NOTE = "处境是给自己看的，不是台词；底下这些事不提。"


def call_kind(tools) -> str:
    """按工具判断是哪条通道：带 felt 的是潜意识（思考关），其余是说（思考开）。"""
    names = {((t.get("function") or {}).get("name") or "") for t in (tools or [])}
    return "appraise" if "felt" in names else "think"


def accepts_timeout(chat) -> bool:
    """chat 实现收不收 timeout=（测试里的 fake 只收三个参数）。"""
    try:
        params = inspect.signature(chat).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "timeout" or p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params)


def ask(chat, messages, tools, choice, *, t0, flags, budget_s=None):
    """一次模型调用：按整轮剩余预算限时；超时/网络抖动重试一次，仍不行返回 None。"""
    budget = BUDGET_S if budget_s is None else float(budget_s)
    for attempt in (1, 2):
        remain = budget - (time.time() - t0)
        if remain < MIN_CALL_S:
            flags["budget"] = True
            return None
        try:
            if accepts_timeout(chat):
                return chat(messages, tools, choice,
                            timeout=min(CALL_TIMEOUT_S, remain)) or {}
            return chat(messages, tools, choice) or {}
        except (TimeoutError, OSError) as exc:
            flags["chat_errors"] = flags.get("chat_errors", 0) + 1
            flags["chat_error"] = type(exc).__name__
            if attempt == 2 or (budget - (time.time() - t0)) < RETRY_MIN_S:
                return None
    return None
