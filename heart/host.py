"""heart 插件宿主：注册、生命周期、事件与意图路由。

只依赖 contracts；核心与插件都通过这里收发，不互相 import。
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

from .contracts import (
    ContractError,
    validate_event,
    validate_intent,
    validate_manifest,
)


class PluginContext:
    """交给插件的最小上下文；拿不到 core 对象，也改不了核心状态。"""

    def __init__(self, host: "PluginHost", manifest: dict[str, Any]) -> None:
        self._host = host
        self.manifest = manifest
        self.config: dict[str, Any] = {}
        self._handlers: list[Callable[[dict[str, Any]], Any]] = []

    def emit(self, event: Mapping[str, Any]) -> list[dict[str, Any]]:
        return self._host.ingest(event)

    def on_intent(self, handler: Callable[[dict[str, Any]], Any]) -> Callable:
        if not callable(handler):
            raise TypeError("on_intent handler must be callable")
        self._handlers.append(handler)
        return handler

    def log(self, message: Any) -> None:
        self._host.log(f"[{self.manifest['id']}] {message}")

    def _deliver(self, intent: dict[str, Any]) -> None:
        if intent["type"] not in self.manifest["consumes"]:
            return
        for handler in list(self._handlers):
            try:
                handler(dict(intent))
            except Exception as exc:  # noqa: BLE001  一个插件坏了不拖垮宿主
                self.log(f"intent handler failed: {type(exc).__name__}: {exc}")


class PluginHost:
    """加载插件并把入站事件/出站意图接起来。

    core: 可调用对象，或带 handle(event) 的对象；返回 intent 列表。
    """

    def __init__(self, core: Any, *, log: Callable[[str], None] | None = None) -> None:
        self._core = core
        self._log = log or (lambda message: print(message, flush=True))
        self._entries: list[dict[str, Any]] = []
        self._started = False

    def log(self, message: str) -> None:
        self._log(message)

    def add(self, plugin: Any, config: Mapping[str, Any] | None = None) -> PluginContext:
        if self._started:
            raise RuntimeError("cannot add plugins after start()")
        manifest = validate_manifest(getattr(plugin, "manifest", None))
        if any(e["manifest"]["id"] == manifest["id"] for e in self._entries):
            raise ContractError(f"duplicate plugin id: {manifest['id']}")
        ctx = PluginContext(self, manifest)
        ctx.config = dict(config or {})
        self._entries.append({
            "plugin": plugin,
            "manifest": manifest,
            "ctx": ctx,
            "disabled": False,
        })
        return ctx

    def start(self) -> None:
        if self._started:
            return
        for entry in self._entries:
            plugin = entry["plugin"]
            ctx = entry["ctx"]
            for name in ("setup", "start"):
                fn = getattr(plugin, name, None)
                if not callable(fn):
                    continue
                try:
                    fn(ctx) if name == "setup" else fn()
                except Exception as exc:  # noqa: BLE001
                    entry["disabled"] = True
                    ctx._handlers.clear()
                    self.log(f"[{entry['manifest']['id']}] {name} failed; plugin disabled: "
                             f"{type(exc).__name__}: {exc}")
                    break
        self._started = True

    def stop(self) -> None:
        for entry in reversed(self._entries):
            if entry["disabled"]:
                continue
            fn = getattr(entry["plugin"], "stop", None)
            if callable(fn):
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[{entry['manifest']['id']}] stop failed: "
                             f"{type(exc).__name__}: {exc}")
        self._started = False

    def _core_handle(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        fn = self._core if callable(self._core) else getattr(self._core, "handle", None)
        if not callable(fn):
            raise ContractError("core must be callable or have handle(event)")
        result = fn(event)
        if result is None:
            return []
        if isinstance(result, Mapping):
            return [dict(result)]
        return [dict(item) for item in result]

    def ingest(self, event: Mapping[str, Any]) -> list[dict[str, Any]]:
        if not self._started:
            raise RuntimeError("host is not started")
        checked_event = validate_event(event)
        intents = [validate_intent(item) for item in self._core_handle(checked_event)]
        for entry in self._entries:
            if entry["disabled"]:
                continue
            for intent in intents:
                entry["ctx"]._deliver(intent)
        return intents
