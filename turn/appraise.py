"""潜意识通道：看 + 记。

只调工具（recall / felt），不产出话。它看到处境、他那句、想翻的旧事；
记下的 felt 是私人的（只写不读）。
它的上下文不传给说的那一边——这就是「思考不进入她的记忆」的结构保证。

    run(prompt, chat, recall_fn, allow_recall=True) ->
        {"tags", "steps", "flags", "recalls"}
"""
from __future__ import annotations

import json
import time

import channel
import felt

MAX_STEPS = 5
MAX_RECALLS = 2

RECALL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "recall",
        "description": "尝试回想之前发生过的某一件事情。先只想起有哪一场；想看那一场的细节，再带 detail 想一次。想不起来也正常，不用每次都回想。",
        "parameters": {
            "type": "object",
            "properties": {
                "when": {"type": "string",
                         "description": "什么时候；有具体钟点就写 YYYY-MM-DD HH:MM（按【现在】的日期），否则写昨晚 / 上周三 / 那次"},
                "who": {"type": "string", "description": "跟谁"},
                "what": {"type": "string", "description": "什么事，一句话"},
                "detail": {"type": "boolean",
                           "description": "想看看那一场的细节时给 true。"},
            },
            "required": ["what"],
        },
    },
}


def _args(tc: dict) -> dict:
    raw = ((tc.get("function") or {}).get("arguments") or "").strip()
    try:
        got = json.loads(raw) if raw else {}
    except ValueError:
        got = {"what": raw[:60], "text": raw[:60]}
    return got if isinstance(got, dict) else {"what": str(got)[:60], "text": str(got)[:60]}


def _messages(prompt) -> list:
    if isinstance(prompt, (list, tuple)):
        return [dict(m) for m in prompt]
    return [{"role": "user", "content": str(prompt)}]


def run(prompt, chat, recall_fn, *, allow_recall: bool = True,
        max_steps: int = MAX_STEPS, max_recalls: int = MAX_RECALLS,
        t0: float | None = None, budget_s=None) -> dict:
    messages = _messages(prompt)
    tags = None
    recalls = 0
    steps = 0
    flags: dict = {}
    t0 = time.time() if t0 is None else t0

    def _do(tc: dict) -> str:
        nonlocal tags, recalls
        name = ((tc.get("function") or {}).get("name") or "")
        if name == "felt":
            tags = felt.parse([tc]) or dict(felt.DEFAULT)
            return ""
        if name == "recall":
            if recalls >= max_recalls:
                flags["recall_over"] = flags.get("recall_over", 0) + 1
                return "（先不想这个了。）"
            recalls += 1
            if recall_fn is None:
                return "（记不清了，好像没有关于这个的记忆。）"
            try:
                return str(recall_fn(_args(tc)))
            except Exception:  # noqa: BLE001  回忆坏了不许弄坏这一轮
                return "（记不清了，好像没有关于这个的记忆。）"
        return "（这个这会儿用不上。）"

    while steps < max_steps:
        steps += 1
        tools = []
        if allow_recall and recalls < max_recalls:
            tools.append(RECALL_SCHEMA)
        tools.append(felt.SCHEMA[0])
        got = channel.ask(chat, messages, tools, "required",
                          t0=t0, flags=flags, budget_s=budget_s)
        if got is None:
            break
        msg = got.get("message") or {}
        content = str(msg.get("content") or "").strip()
        tcs = msg.get("tool_calls") or []
        if not tcs:
            # 记账前想说话：这里不是说话的那一层，不保留成草稿。
            if content:
                flags["content_ignored"] = flags.get("content_ignored", 0) + 1
                messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user",
                             "content": "（这一轮只调工具记下来，不写要发出去的话。）"})
            continue
        messages.append({"role": "assistant", "content": content, "tool_calls": tcs})
        for tc in tcs:
            messages.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                             "content": _do(tc)})
        if tags is not None:
            return {"tags": tags, "steps": steps, "flags": flags, "recalls": recalls}
    flags["no_felt"] = True
    if steps >= max_steps:
        flags["max_steps"] = True
    return {"tags": tags, "steps": steps, "flags": flags, "recalls": recalls}
