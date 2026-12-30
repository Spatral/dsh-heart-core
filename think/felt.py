"""`felt`：潜意识那一笔的记录，改成一次工具调用。

两通道（12-19）之后：`felt` 只在 appraise 通道里调，它的**回执仍为空串**，
说话那一边根本看不到这次调用。里面的字段分两类：

**只写**（私人的）：`net / impact / scene / mood_tag / anchor / predict /
when / loop / surprise / locus / control`——只改变 mood/body/scene/账/下一轮；
不喂回给她。自然语言的 `feeling` 已撤（只曾用于账的 episode，属于把
潜意识写成经历）。

`basis` / `unknown` 例外：不是状态，也不落状态文件；这是这轮交给说侧的证据：
`basis` = 开口可能要用的事实（事实 + 出处），`unknown` = 他问了但查无的事项名。
说侧只能拿它们来说关于他/过去/本场的事，自己不许补。

**归一化在这里做**：模型可能写 "settled" / "做到了" / "算了"，统一成
`settled` / `missed` / `given_up`；locus/control 同理。下游只认那几组值。
"""
from __future__ import annotations

import json
import os
import sys

_DYN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dynamics")
if _DYN not in sys.path:
    sys.path.append(_DYN)
from net import canon  # noqa: E402  规范写法 "+"/"-"/"0"（和 think 一致）

PROPS = {
    "net": {"type": "string", "description": "偏好(1) / 偏坏(-1) / 没起伏(0)"},
    "impact": {"type": "integer", "description": "按多久缓过来：1 说完就过 … 5 好几天"},
    "scene": {"type": "string", "description": "这会儿身上和周围的样子，一句；没变就写「没变」"},
    "mood_tag": {"type": "string", "description": "这件事留下的一个词"},
    "anchor": {"type": "string", "description": "心里那件还没落地的；自己的约定/打算以「我」开头（如「我醒了先戳他」）；等他的别写成「我等他…」，直接写那件事（如「牌店和几点还没报」）；没有就空着"},
    "predict": {"type": "string", "description": "我猜他大概会怎么应（一句话）；没有就空着"},
    "when": {"type": "string", "description": "他大概什么时候会：能精确到分钟就按【现在】的日期写本地时间 YYYY-MM-DD HH:MM；只说得清时段才写 这会儿 / 今晚 / 明早；没给准时候就空着"},
    "loop": {"type": "string", "description": "浮现或翻到里标着「还没落地」的那笔：settled / missed / given_up；没有就空着"},
    "surprise": {"type": "string", "description": "matched / partial / none"},
    "locus": {"type": "string", "description": "这事怪谁：我 / 他 / 不怪"},
    "control": {"type": "string", "description": "他那侧改不改得动：能 / 不能"},
    "recall": {"type": "array", "items": {"type": "string"},
               "description": "想翻的旧事（一般走 recall 工具，这里留空）"},
    "basis": {
        "type": "array",
        "description": "这一轮开口可能要用到的事实，最多三条；每条 {what, source}。"
                       "what 只写事实（他说过什么、画像里写着什么、本场发生过什么），不写判词/该不该提；"
                       "source 只放他的原话片段或画像原文，不放你自己说的话。没有就空着。",
        "items": {
            "type": "object",
            "properties": {
                "what": {"type": "string"},
                "source": {"type": "string"},
            },
            "required": ["what"],
        },
    },
    "unknown": {
        "type": "array",
        "items": {"type": "string"},
        "description": "他这句问到、或要给具体答案，但处境、画像和翻到的里都没有的外部事实"
                       "（如「他的饮品偏好」），最多三条。查不到就写这里，别拿常理补一个值；"
                       "他只是在接你上一句时，别把「他指的是哪件事」写进来（看本场对话）。",
    },
}
REQUIRED = ["net", "impact", "locus", "control"]

SCHEMA = [{
    "type": "function",
    "function": {
        "name": "felt",
        "description": "把这一轮心里那点东西记下来，同时更新「这一场」。不用提它，也不要说你记了什么。",
        "parameters": {"type": "object", "properties": PROPS, "required": REQUIRED},
    },
}]

_LOOP = {"settled": "settled", "做到了": "settled", "兑现": "settled", "settle": "settled",
         "missed": "missed", "没来": "missed", "失约": "missed", "没等到": "missed",
         "given_up": "given_up", "算了": "given_up", "不问了": "given_up",
         "放下": "given_up", "giveup": "given_up"}
_SURPRISE = {"matched": "matched", "对上": "matched", "一致": "matched",
             "partial": "partial", "一半": "partial", "部分": "partial",
             "none": "none", "没有": "none", "落空": "none"}
_LOCUS = {"self": "self", "我": "self", "自己": "self",
          "other": "other", "他": "other", "对方": "other",
          "none": "none", "不怪": "none", "都不怪": "none"}
_CONTROL = {"controllable": "controllable", "能": "controllable", "改得动": "controllable",
            "uncontrollable": "uncontrollable", "不能": "uncontrollable", "改不动": "uncontrollable"}

# anchor / mood_tag 的约束从老 `think.validate` 搬回来：一句话不是那一点，问句是预测不是期望
ANCHOR_CAP = 12
_ANCHOR_GUESS = ("会不会", "是不是", "能不能", "要不要")
MOOD_TAGS = ("平静", "开心", "得意", "担心", "烦", "委屈", "别扭", "失落", "兴奋", "说不上来")

DEFAULT = {"net": "", "impact": 0, "scene": "", "mood_tag": "",
           "anchor": "", "predict": "", "when": "", "loop": "", "surprise": "", "locus": "",
           "control": "", "recall": [], "basis": [], "unknown": []}

BASIS_MAX = 3
BASIS_WHAT = 80
BASIS_SOURCE = 200
UNKNOWN_MAX = 3
UNKNOWN_CAP = 40


def _basis(raw) -> list:
    """只收 0-3 条 {what, source}；字符串也收（当 what）。"""
    out = []
    if not isinstance(raw, list):
        return out
    for it in raw:
        if isinstance(it, dict):
            what = " ".join(str(it.get("what") or "").split())
            source = " ".join(str(it.get("source") or "").split())
        else:
            what = " ".join(str(it or "").split())
            source = ""
        if not what and source:
            what, source = source, ""
        if not what:
            continue
        out.append({"what": what[:BASIS_WHAT], "source": source[:BASIS_SOURCE]})
        if len(out) >= BASIS_MAX:
            break
    return out


def _unknown(raw) -> list:
    out = []
    if not isinstance(raw, list):
        return out
    for x in raw:
        name = " ".join(str(x or "").split())
        if name:
            out.append(name[:UNKNOWN_CAP])
        if len(out) >= UNKNOWN_MAX:
            break
    return out


def _pick(m, key: str) -> str:
    v = str(m.get(key) or "").strip().lower()
    return v if v in m else ""


def normalize(args: dict) -> dict:
    """模型给的值 → 下游认的值。认不出就留空（下游按空处理）。"""
    out = dict(DEFAULT)
    args = args if isinstance(args, dict) else {}
    for k in ("scene", "mood_tag", "predict", "when"):
        out[k] = str(args.get(k) or "").strip()
    if out["mood_tag"] not in MOOD_TAGS:
        out["mood_tag"] = ""
    anchor = str(args.get("anchor") or "").strip()
    if (any(w in anchor for w in _ANCHOR_GUESS)
            or "?" in anchor or "？" in anchor or anchor.endswith(("吗", "么", "呢"))):
        out["anchor_guess"] = True       # 写成问句了：那是预测，不是期望
        anchor = ""                      # 猜的不当锚点
    if len(anchor) > ANCHOR_CAP:
        # 12-20：长锚点不再整条丢。展示时 store 会截到 12 字，全文进 want。
        out["anchor_long"] = len(anchor)
    out["anchor"] = anchor
    net = str(args.get("net") or "").strip()
    out["net"] = canon(net, default="") if net else ""
    try:
        out["impact"] = max(0, min(5, int(str(args.get("impact") or "0").strip()[:1] or 0)))
    except (TypeError, ValueError):
        out["impact"] = 0
    out["loop"] = _pick(_LOOP, str(args.get("loop") or "").strip().lower())
    out["surprise"] = _pick(_SURPRISE, str(args.get("surprise") or "").strip().lower())
    out["locus"] = _pick(_LOCUS, str(args.get("locus") or "").strip().lower())
    out["control"] = _pick(_CONTROL, str(args.get("control") or "").strip().lower())
    recall = args.get("recall")
    if isinstance(recall, list):
        out["recall"] = [str(x).strip() for x in recall if str(x).strip()][:2]
    out["basis"] = _basis(args.get("basis"))
    out["unknown"] = _unknown(args.get("unknown"))
    return out


def parse(tool_calls: list) -> dict | None:
    """从 tool_calls 里找 felt；返回归一化后的字段，没有就 None。"""
    for tc in tool_calls or []:
        fn = (tc.get("function") or {})
        if fn.get("name") != "felt":
            continue
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (ValueError, TypeError):
            return dict(DEFAULT)
        return normalize(args)
    return None
