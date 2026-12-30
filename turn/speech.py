"""意识通道：说。

每条消息从主线的 messages 继续：本场原话（他/我交替）+ 当前这条处境/依据 +
他刚发来的这句。没有 felt、没有 recall、没有合思说明、没有草稿。
这里只负责把话说出去；动作（门铃、写文件）另给可选工具。

    run(prompt_or_messages, chat, ring_fn=..., extra_tools=..., tool_fn=...) ->
        {"say", "steps", "flags"}
"""
from __future__ import annotations

import json
import time

import channel

MAX_STEPS = 5


def _messages(prompt) -> list:
    if isinstance(prompt, (list, tuple)):
        return [dict(m) for m in prompt]
    return [{"role": "user", "content": str(prompt)}]


def _args(tc: dict) -> dict:
    raw = ((tc.get("function") or {}).get("arguments") or "").strip()
    try:
        got = json.loads(raw) if raw else {}
    except ValueError:
        got = {"text": raw[:60]}
    return got if isinstance(got, dict) else {"text": str(got)[:60]}


def run(prompt, chat, *, ring_fn=None, ring_schema=None, max_rings: int = 1,
        extra_tools: list | None = None, tool_fn=None,
        max_steps: int = MAX_STEPS, t0: float | None = None, budget_s=None) -> dict:
    extra_tools = list(extra_tools or [])
    extra_names = {((t.get("function") or {}).get("name") or "") for t in extra_tools}
    ring_name = ""
    if ring_fn is not None and ring_schema:
        ring_name = ((ring_schema.get("function") or {}).get("name") or "ring")
    tools = []
    if ring_fn is not None and ring_schema:
        tools.append(ring_schema)
    tools += extra_tools

    messages = _messages(prompt)
    draft = ""
    rings = 0
    steps = 0
    flags: dict = {}
    t0 = time.time() if t0 is None else t0

    def _do(tc: dict) -> str:
        nonlocal rings
        name = ((tc.get("function") or {}).get("name") or "")
        if name == ring_name and ring_fn is not None and rings < max_rings:
            rings += 1
            try:
                out = ring_fn(_args(tc))
            except Exception:  # noqa: BLE001  门铃坏了不许弄坏这一轮
                out = "（门铃没按成。）"
            flags["ring"] = rings
            return str(out)
        if name in extra_names and tool_fn is not None:
            try:
                return str(tool_fn(name, _args(tc)))
            except Exception as exc:  # noqa: BLE001  场景工具坏了不许弄坏这一轮
                return f"（没做成：{type(exc).__name__}）"
        if name == ring_name and ring_fn is not None:
            flags["ring_over"] = flags.get("ring_over", 0) + 1
            return "（一下就够了。）"
        return "（这个这会儿用不上。）"

    while steps < max_steps:
        steps += 1
        got = channel.ask(chat, messages, tools or None,
                          "auto" if tools else "none",
                          t0=t0, flags=flags, budget_s=budget_s)
        if got is None:
            flags["no_speech"] = True
            return {"say": draft, "steps": steps, "flags": flags}
        msg = got.get("message") or {}
        content = str(msg.get("content") or "").strip()
        tcs = msg.get("tool_calls") or []
        if tcs:
            messages.append({"role": "assistant", "content": content, "tool_calls": tcs})
            if content:
                draft = content
            for tc in tcs:
                messages.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                                 "content": _do(tc)})
            continue
        if content:
            return {"say": content, "steps": steps, "flags": flags}
        if draft:
            return {"say": draft, "steps": steps, "flags": flags}
        messages.append({"role": "user", "content": "（接着说。就一句。）"})
    flags["no_speech"] = True
    if steps >= max_steps:
        flags["max_steps"] = True
    return {"say": "", "steps": steps, "flags": flags}
