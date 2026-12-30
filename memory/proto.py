"""线上格式：一行一个 JSON。

请求： {"id": 7, "op": "recall", "args": {"query": "打工人", "k": 5}}
应答： {"id": 7, "ok": true,  "result": {...}}
       {"id": 7, "ok": false, "error": {"code": "BAD_ARGS", "message": "..."}}

这一层只做格式和 op 校验，不碰数据库 —— 存取在 store.py，分发在 server.py。
"""
import json

# 全部接口。没实现的留在 PLANNED 里回 NOT_IMPLEMENTED，
# 不静默忽略：客户端要能分清"还没做"和"参数错了"。
#
# episode_open 是 B2 第一刀（`ops.db #123`）留下的字段级接口；
# 收尾/合并各有自己的 op，不再有"改一列"的通用接口。
OPS = (
    "health", "recall", "raw_search", "remember", "turn", "see",
    "episode_open",
    # 记忆图：原话入库（顺手连发送者）、一跳邻居（只给 kind/id/S/at）、联想（走一两步）
    "raw_add", "raw_delete", "raw_search", "links_neighbors", "associate",
    # 账：期望 + 预测两栏（缺一不可）；开账 / 取一条 / 带结局关账
    "surface", "expect_open", "expect_list", "expect_close",
    # 记忆阶梯：算 t/S、压档（`ops.db #338`）。daily cron 调，唯一写者是 memoryd
    "strength_sweep",
    # 被想起一次：S 按 FSRS 推一格（记忆 / 经历都认，id 自己带）
    "reinforce",
    # 记忆/实体的写（从插件搬进来，单一写者收尾）
    "mem_retire", "mem_restore", "mem_delete", "mem_purge", "mem_link",
    "raw_prune",
    "entity_upsert", "entity_set", "entity_merge",
    # 注入去重 / 浮现冷却的小状态（只有 memoryd 写的 KV）
    "gate_put", "gate_get",
    # 注入：只留人物摘要 entity（12-17 其余块删）
    "inject",
)
# 没有排期未实现的接口：清单空了就是空的，不拿"以后会做"占位。
PLANNED = ()


class ProtocolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def parse(line: str) -> tuple[int | None, str, dict]:
    """一行请求 → (id, op, args)。格式不对抛 ProtocolError。"""
    try:
        msg = json.loads(line)
    except Exception:  # noqa: BLE001
        raise ProtocolError("BAD_JSON", "request must be one JSON object per line")
    if not isinstance(msg, dict):
        raise ProtocolError("BAD_JSON", "request must be an object")
    raw_id = msg.get("id")
    if raw_id is not None and not isinstance(raw_id, (int, str)):
        raise ProtocolError("BAD_ID", "id must be an integer or a string")
    op = msg.get("op")
    if not isinstance(op, str) or not op.strip():
        raise ProtocolError("BAD_OP", "op is required")
    op = op.strip()
    if op not in OPS:
        raise ProtocolError("UNKNOWN_OP", f"unknown op '{op}' (have: {', '.join(OPS)})")
    args = msg.get("args") or {}
    if not isinstance(args, dict):
        raise ProtocolError("BAD_ARGS", "args must be an object")
    return raw_id, op, args


def ok(raw_id, result: dict) -> bytes:
    return (json.dumps({"id": raw_id, "ok": True, "result": result}, ensure_ascii=False) + "\n").encode("utf-8")


def err(raw_id, code: str, message: str) -> bytes:
    return (
        json.dumps(
            {"id": raw_id, "ok": False, "error": {"code": code, "message": message}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
