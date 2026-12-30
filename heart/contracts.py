"""heart v1 契约：入站事件 / 出站意图 / 插件清单。

这一层只校验形状，不 import v2 业务模块，也不认识 QQ 或平台。
缺字段直接报错，调用方不得猜默认值。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Mapping

CONTRACT_VERSION = 1

EVENT_TYPES = ("chat.message", "clock.tick", "diary.due")
INTENT_TYPES = ("intent.speak", "intent.silence", "intent.reach_out")
PLUGIN_KINDS = ("channel", "rhythm", "archive")
SESSION_KINDS = ("group", "private", "local")
ACTOR_KINDS = ("owner", "member", "system")

_RANGE_RE = re.compile(r"^(>=|<=|==|=|>|<)?\s*(\d+(?:\.\d+){0,2})$")


class ContractError(ValueError):
    """契约不成立时抛出。"""


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")
    return value


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractError(f"{name} must be an object")
    return value


def _iso(value: Any, name: str) -> str:
    s = _text(value, name)
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError(f"{name} must be ISO-8601") from exc
    return s


def _version(value: Any) -> int:
    if type(value) is not int or value != CONTRACT_VERSION:
        raise ContractError(f"v must be {CONTRACT_VERSION}")
    return value


def _ver_tuple(value: Any) -> tuple[int, int, int]:
    if isinstance(value, int):
        parts = (value,)
    elif isinstance(value, str):
        s = value.strip().lstrip("v")
        if not re.fullmatch(r"\d+(?:\.\d+){0,2}", s):
            raise ContractError(f"bad version: {value!r}")
        parts = tuple(int(p) for p in s.split("."))
    else:
        raise ContractError(f"bad version: {value!r}")
    parts = parts + (0,) * (3 - len(parts))
    return parts  # type: ignore[return-value]


def contract_accepts(spec: str, version: Any = CONTRACT_VERSION) -> bool:
    """检查插件声明的契约范围是否覆盖当前版本，例如 >=1 <2。"""
    _text(spec, "manifest.contract")
    current = _ver_tuple(version)
    for part in str(spec).split():
        m = _RANGE_RE.match(part)
        if not m:
            raise ContractError(f"bad contract range token: {part!r}")
        op = m.group(1) or "=="
        target = _ver_tuple(m.group(2))
        ok = {
            ">=": current >= target,
            "<=": current <= target,
            ">": current > target,
            "<": current < target,
            "==": current == target,
            "=": current == target,
        }[op]
        if not ok:
            return False
    return True


def validate_event(raw: Mapping[str, Any]) -> dict[str, Any]:
    obj = dict(_mapping(raw, "event"))
    for key in ("v", "id", "type", "time", "source", "session", "actor", "payload"):
        if key not in obj:
            raise ContractError(f"event.{key} is required")
    _version(obj["v"])
    _text(obj["id"], "event.id")
    if obj["type"] not in EVENT_TYPES:
        raise ContractError(f"unknown event type: {obj['type']!r}")
    _iso(obj["time"], "event.time")
    _text(obj["source"], "event.source")

    session = dict(_mapping(obj["session"], "event.session"))
    _text(session.get("id"), "event.session.id")
    if session.get("kind") not in SESSION_KINDS:
        raise ContractError("event.session.kind must be group/private/local")
    obj["session"] = session

    actor = dict(_mapping(obj["actor"], "event.actor"))
    _text(actor.get("id"), "event.actor.id")
    if actor.get("kind") not in ACTOR_KINDS:
        raise ContractError("event.actor.kind must be owner/member/system")
    obj["actor"] = actor

    payload = dict(_mapping(obj["payload"], "event.payload"))
    obj["payload"] = payload
    if obj["type"] == "chat.message":
        if "text" not in payload or not isinstance(payload["text"], str):
            raise ContractError("chat.message payload.text must be a string")
        if "opening" in payload and not isinstance(payload["opening"], bool):
            raise ContractError("chat.message payload.opening must be bool")
    if obj.get("reply_to") is not None:
        _text(obj["reply_to"], "event.reply_to")
    return obj


def validate_intent(raw: Mapping[str, Any]) -> dict[str, Any]:
    obj = dict(_mapping(raw, "intent"))
    for key in ("v", "type", "time"):
        if key not in obj:
            raise ContractError(f"intent.{key} is required")
    _version(obj["v"])
    if obj["type"] not in INTENT_TYPES:
        raise ContractError(f"unknown intent type: {obj['type']!r}")
    _iso(obj["time"], "intent.time")

    if obj.get("session_id") is not None:
        _text(obj["session_id"], "intent.session_id")
    if obj["type"] in ("intent.speak", "intent.silence") and not obj.get("session_id"):
        raise ContractError(f"{obj['type']} requires session_id")

    if obj["type"] in ("intent.speak", "intent.reach_out"):
        _text(obj.get("text"), "intent.text")
    elif obj.get("text") is not None and not isinstance(obj["text"], str):
        raise ContractError("intent.text must be a string")

    if obj.get("style") is not None:
        obj["style"] = dict(_mapping(obj["style"], "intent.style"))
    if obj.get("in_reply_to") is not None:
        _text(obj["in_reply_to"], "intent.in_reply_to")
    return obj


def validate_manifest(raw: Mapping[str, Any]) -> dict[str, Any]:
    obj = dict(_mapping(raw, "manifest"))
    for key in ("id", "version", "kind", "contract", "emits", "consumes"):
        if key not in obj:
            raise ContractError(f"manifest.{key} is required")
    _text(obj["id"], "manifest.id")
    _text(obj["version"], "manifest.version")
    if obj["kind"] not in PLUGIN_KINDS:
        raise ContractError("manifest.kind must be channel/rhythm/archive")
    _text(obj["contract"], "manifest.contract")

    for field, allowed in (("emits", EVENT_TYPES), ("consumes", INTENT_TYPES)):
        if not isinstance(obj[field], list):
            raise ContractError(f"manifest.{field} must be a list")
        for value in obj[field]:
            if value not in allowed:
                raise ContractError(f"manifest.{field} has unknown value {value!r}")

    if not contract_accepts(obj["contract"]):
        raise ContractError(f"plugin does not support contract {CONTRACT_VERSION}")
    return obj
