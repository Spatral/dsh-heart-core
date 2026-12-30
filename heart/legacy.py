"""把现有 v2 的一轮接到 heart 事件上。

只做参数翻译和结果形状转换，不改 turn 的任何判定。
真正的业务仍在 turn.run；渠道插件只看到 intent。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from .contracts import validate_event

CLOCK = Callable[[], str]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


_now_iso = now_iso


def turn_result_to_intents(
    result: Mapping[str, Any],
    event: Mapping[str, Any],
    *,
    clock: CLOCK = _now_iso,
) -> list[dict[str, Any]]:
    """把 turn.run/do_turn 的返回结果翻成 heart 意图。"""
    if not isinstance(result, Mapping):
        raise TypeError("turn result must be an object")
    when = clock()
    e = validate_event(event)
    session_id = e["session"]["id"]
    messages = [m for m in (result.get("messages") or []) if str(m).strip()]
    if result.get("silent") or not messages:
        return [{
            "v": 1,
            "type": "intent.silence",
            "time": when,
            "session_id": session_id,
            "in_reply_to": e["id"],
        }]

    style_base: dict[str, Any] = {}
    if "topic_end" in result:
        style_base["topic_end"] = bool(result.get("topic_end"))
    if "emoji" in result:
        style_base["emoji"] = list(result.get("emoji") or [])
    intents = []
    for index, text in enumerate(messages, 1):
        style = dict(style_base)
        style.update({"part": index, "total": len(messages)})
        intents.append({
            "v": 1,
            "type": "intent.speak",
            "time": when,
            "session_id": session_id,
            "in_reply_to": e["id"],
            "text": str(text),
            "style": style,
        })
    return intents


class TurnCore:
    """事件 → 现有 turn 入口 → 行为意图。"""

    def __init__(self, run_turn: Callable[[dict[str, Any]], Mapping[str, Any]],
                 *, clock: CLOCK = _now_iso) -> None:
        self._run_turn = run_turn
        self._clock = clock

    def run(self, event: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """返回 (意图, 原结果)。非 chat 事件由别的核心处理。"""
        e = validate_event(event)
        if e["type"] != "chat.message":
            return [], None
        payload = e["payload"]
        args = {
            "cid": e["session"]["id"],
            "who": e["actor"]["id"],
            "text": payload["text"],
            "name": str(payload.get("name") or ""),
            "group": e["session"]["kind"] == "group",
            "opening": bool(payload.get("opening", False)),
        }
        result = self._run_turn(args)
        return turn_result_to_intents(result, e, clock=self._clock), dict(result)

    def handle(self, event: Mapping[str, Any]) -> list[dict[str, Any]]:
        return self.run(event)[0]
