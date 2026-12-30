"""她这一层：内在（身体/心情/感受/记忆）与外在（说话/写法/出口）的公共入口。

两通道（12-19）：
    appraise（潜意识）  看 + 记：处境 + 他那句 + recall/felt，不产出话
    speak（意识）       说：处境（潜意识写下的状态读回）+ 他那句 + 风格，无工具记录

场景（v2/scenes/）只提供处境、工具和出口；取记忆、两边调用都在这里。
"""
from __future__ import annotations

import copy
import inspect
import json
import os
import sys
import time

V2 = os.path.dirname(os.path.abspath(__file__))
if V2 not in sys.path:
    sys.path.insert(0, V2)
for _sub in ("turn", "think", "say", "situation", "dynamics", "commit",
             "memory", "recall", "bell"):
    _p = os.path.join(V2, _sub)
    if _p not in sys.path:
        sys.path.append(_p)

import appraise as appraise_mod  # noqa: E402
import body  # noqa: E402
import charge  # noqa: E402
import mood  # noqa: E402
import speech as speech_mod  # noqa: E402
import think  # noqa: E402
import settings as v2settings  # noqa: E402

MOOD_STATE = os.getenv("V2_MOOD_STATE", os.path.join(V2, "state", "mood.json"))
BODY_STATE = os.getenv("V2_BODY_STATE", os.path.join(V2, "state", "body.json"))
# 场景没有外部 QQ 会话时，默认用用户的私聊域当她的记忆域（房间/日记/空间）。
OWNER = v2settings.owner_qq()
OWNER_CID = v2settings.owner_cid()


def project_state(tags: dict, *, cid: str, who: str, his_text: str = "",
                  open_acct: dict | None = None, mirror: bool | None = None,
                  mood_store: dict | None = None, body_store: dict | None = None,
                  scene_data: dict | None = None) -> dict:
    """这一轮 felt 的落点先算成投影（不落盘）。

    说侧看「结果」：心情七档 / 身体 / 场景；不是 felt 数值。说后由场景的
    settle（或 turn.run 的账段）把同一份存盘。cd 由 charge.pick 一次决定；
    body.charge / scene.update 都是确定性函数，可同输入再算。
    """
    import scene as scene_mod
    import situation as situation_mod
    tg = tags or {}
    ms = copy.deepcopy(mood_store if mood_store is not None else _load_mood())
    bs = dict(body_store if body_store is not None else body.load())
    sd = dict(scene_data if scene_data is not None else scene_mod.load())
    if mirror is None:
        try:
            mirror = bool(situation_mod.mirror_block(who).strip())
        except Exception:  # noqa: BLE001
            mirror = False
    outcome = str(tg.get("loop") or "").strip().lower()
    settled = bool(open_acct) and outcome in ("settled", "given_up", "missed")
    shot = charge.pick(tg, settled, mirror=bool(mirror),
                       acct_impact=int((open_acct or {}).get("impact") or 0))
    if shot:
        mood.add(ms, shot[0], shot[1])
    ms = mood.prune(ms)
    pbody = body.charge(bs, tg.get("net"), tg.get("impact"), his_text=str(his_text))
    pscene = scene_mod.update(cid, str(tg.get("scene") or ""), his_text=str(his_text),
                          her_text="", data=sd)
    return {"mood": ms, "body": pbody, "scene": pscene, "shot": shot,
            "settled": settled, "mirror": bool(mirror)}


def compose(context: str, *, spec: str | None = None) -> str:
    """场景给的处境 → 提示词。默认用意识的场景规格（场景不用自己背 think 的规则）。"""
    return "\n\n".join(p for p in (
        spec if spec is not None else think.speak_scene_spec(),
        str(context or "").strip(),
    ) if p)


def surface_items(cue: dict | None, *, mem=None, write_state: bool = True,
                  limit: int = 3, skip_ids=None) -> list:
    """取这一轮想起的东西。只走 memory 的 surface op；取不到就当这轮不想起。"""
    if not cue:
        return []
    if skip_ids is None:
        skip_ids = cue.get("skip_ids") or []
    try:
        if mem is None:
            from client import MemorydClient
            mem = MemorydClient(timeout=30)
        r = mem.call(
            "surface",
            cid=str(cue.get("cid") or ""),
            who=str(cue.get("who") or ""),
            his_text=str(cue.get("his") or ""),
            her_text=str(cue.get("her") or ""),
            query=str(cue.get("query") or cue.get("his") or ""),
            limit=int(cue.get("limit") or limit),
            skip_ids=list(skip_ids or []),
            write_state=bool(write_state),
        )
        return list((r or {}).get("items") or [])
    except Exception:  # noqa: BLE001
        return []


def _nargs(fn) -> int:
    try:
        return len(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return 3


def _build(fn, items, surface_text, channel, state=None):
    """prompt_builder 收 channel；说侧再收 appraise 的 state（老 builder 不接也行）。"""
    n = _nargs(fn)
    if n >= 4:
        return fn(items, surface_text, channel, state)
    if n >= 3:
        return fn(items, surface_text, channel)
    return fn(items, surface_text)


def _with_history(prompt, history, final_user: str = "") -> list:
    """主线原话 + 本轮处境 prompt；他刚发的这句另起一条 user 消息。

    顺序：history（他=user / 我=assistant）→ 处境/规则（user）→ 他刚发的这句（user）。
    他这句不再塞进处境块末尾：它是一条干净的 user 消息，和前面他说过的话同形。
    """
    msgs = [dict(m) for m in (history or [])]
    if isinstance(prompt, (list, tuple)):
        msgs.extend(dict(m) for m in prompt)
    else:
        msgs.append({"role": "user", "content": str(prompt)})
    if str(final_user or "").strip():
        msgs.append({"role": "user", "content": str(final_user)})
    return msgs


def encounter(context: str = "", *, cue: dict | None = None, chat, mem=None,
              spec: str | None = None, prompt_builder=None, allow_recall: bool = False,
              recall_fn=None, ring_fn=None, ring_schema=None, extra_tools=None,
              tool_fn=None, max_steps: int | None = None, policy: dict | None = None,
              history=None, final_user: str = "", basis_filter=None) -> dict:
    """一次相遇：取记忆 → 潜意识（appraise）→ 状态 → 意识（speak）→（按 policy 落心情/身体）。

    场景只给 context / cue / tools / policy；取记忆、两边调用和状态都在这里。
    `prompt_builder(items, surface_text, channel[, state]) -> str`，channel 是
    "appraise"（潜意识）或 "speak"（意识）；说侧那次会多收 appraise 的 tags
    （state），QQ 用它只取本轮 basis/unknown 和挂着的账；老的三参 builder 照常收。
    `history` 是主线的原话 messages（他=user、我=assistant，见 situation/scene_flow.py），
    两个通道都从这份前缀分叉：appraise 走支线，speak 继续主线。
    """
    history = [dict(m) for m in (history or [])]
    policy = dict(policy or {})
    items: list = []
    surface_text = ""
    if cue is not None and policy.get("surface", True):
        items = surface_items(
            cue, mem=mem, write_state=policy.get("surface_write", True),
            limit=int(policy.get("surface_limit") or 3),
            skip_ids=policy.get("skip_ids"))
        cb = policy.get("on_surface")
        if callable(cb):
            try:
                cb(items)
            except Exception:  # noqa: BLE001
                pass
        try:
            import situation as _situation
            surface_text = _situation.surface_block(items, cid=str((cue or {}).get("cid") or ""))
        except Exception:  # noqa: BLE001
            surface_text = ""

    def _prompt(channel: str, state=None) -> str:
        if prompt_builder is not None:
            return _build(prompt_builder, items, surface_text, channel, state)
        ctx = "\n\n".join(x for x in (str(context or "").strip(), surface_text) if x)
        spec_ = spec if spec is not None else (
            think.appraise_scene_spec() if channel == "appraise" else think.speak_scene_spec())
        return compose(ctx, spec=spec_)

    t0 = time.time()
    if recall_fn is None:
        def recall_fn(_args):
            return ""
    ar = appraise_mod.run(_with_history(_prompt("appraise"), history, final_user), chat,
                          recall_fn, allow_recall=allow_recall, t0=t0)
    tags = ar.get("tags")
    steps = int(ar.get("steps") or 0)
    flags: dict = {"appraise_steps": steps}
    flags.update(ar.get("flags") or {})
    flags["recalls"] = int(ar.get("recalls") or 0)
    if tags and callable(basis_filter):
        try:
            before = list(tags.get("basis") or [])
            after = list(basis_filter(before))
            if len(after) < len(before):
                flags["basis_dropped"] = len(before) - len(after)
            elif len(after) > len(before):
                flags["basis_added"] = len(after) - len(before)
            tags["basis"] = after
        except Exception as exc:  # noqa: BLE001  证据门坏了只记名，不弄坏这一轮
            flags["basis_filter_error"] = type(exc).__name__
    if tags:
        flags["basis"] = list(tags.get("basis") or [])
        flags["unknown"] = list(tags.get("unknown") or [])

    say = ""
    if tags is None:
        # 潜意识没记下来：这一轮不说（和旧合思「先记再说」一样）。
        flags["no_speech"] = True
        sr = {"flags": {}, "steps": 0}
    else:
        sr = speech_mod.run(_with_history(_prompt("speak", tags), history, final_user), chat,
                            ring_fn=ring_fn, ring_schema=ring_schema,
                            extra_tools=extra_tools, tool_fn=tool_fn,
                            max_steps=int(max_steps or speech_mod.MAX_STEPS),
                            t0=t0)
        say = str(sr.get("say") or "")
        flags["speak_steps"] = int(sr.get("steps") or 0)
        steps += flags["speak_steps"]
        for k, v in (sr.get("flags") or {}).items():
            if k == "chat_errors":
                flags[k] = int(flags.get(k, 0)) + int(v or 0)
            elif k == "budget":
                flags[k] = bool(flags.get(k) or v)
            else:
                flags[k] = v

    out = {
        "say": say,
        "tags": tags or {},
        "steps": steps,
        "flags": flags,
        "items": items,
        "surface": [
            {"id": it.get("id"), "kind": it.get("kind"), "state": it.get("state"),
             "why": it.get("why")} for it in items if it.get("id")],
    }
    charges = {}
    settle_cfg = policy.get("settle")
    if isinstance(settle_cfg, dict):
        cfg = dict(settle_cfg)
        if cfg.get("scene_on"):
            cfg["her_text"] = say
        charges = settle(out.get("tags") or {}, **cfg)
    out["charges"] = charges
    return out


def _load_mood() -> dict:
    try:
        with open(MOOD_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_mood(store: dict) -> None:
    os.makedirs(os.path.dirname(MOOD_STATE), exist_ok=True)
    tmp = MOOD_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, MOOD_STATE)


def settle(tags: dict, *, dry: bool = False, mood_on: bool = True,
           body_on: bool = True, his_text: str = "", mirror: bool = False,
           settled: bool = False, acct_impact: int = 0,
           cid: str = "", scene_on: bool = False, her_text: str = "") -> dict:
    """场景走完潜意识之后，由场景决定要不要落到她的身体/心情/场景。

    只说体/心情/场景（内在）；QQ 的账、好感、原话入库不在这里。
    """
    out: dict = {}
    if dry:
        return out
    tags = tags or {}
    if mood_on:
        try:
            shot = charge.pick(tags, settled, mirror=mirror, acct_impact=acct_impact)
            if shot:
                store = _load_mood()
                mood.add(store, shot[0], shot[1])
                _save_mood(mood.prune(store))
                out["mood"] = shot
        except Exception as exc:  # noqa: BLE001  心情坏了不弄坏这一轮
            out["mood_error"] = type(exc).__name__
    if body_on:
        try:
            store = body.load(BODY_STATE)
            store = body.charge(store, tags.get("net"), tags.get("impact"),
                                his_text=his_text)
            body.save(store, BODY_STATE)
            out["body"] = body.brief(store)
        except Exception as exc:  # noqa: BLE001
            out["body_error"] = type(exc).__name__
    if scene_on and cid:
        try:
            import scene as scene_mod
            before = scene_mod.load()
            after = scene_mod.update(str(cid), str(tags.get("scene") or ""),
                                     his_text=str(his_text or ""),
                                     her_text=str(her_text or ""), data=before)
            if after != before:
                scene_mod.save(after)
            out["scene"] = str(tags.get("scene") or "")[:40]
        except Exception as exc:  # noqa: BLE001
            out["scene_error"] = type(exc).__name__
    return out
