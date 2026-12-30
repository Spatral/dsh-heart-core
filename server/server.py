"""一轮编排的服务端：unix socket，一行一个 JSON。

    {"op":"turn","cid":"用户:FriendMessage:YOUR_OWNER_QQ","who":"YOUR_OWNER_QQ","text":"…"}
    → {"ok":true,"result":{"messages":[…],"expect":"…","silent":false,"ms":{…}}}

**为什么是服务而不是库**：这一轮要跑两次模型、读记忆、写账、写心情。
它是一个进程里的事，不该塞进 QQ 插件的协程里；插件只发一句、收几条，然后自己发出去。

模型调用全部直连（12-15 起）。以前走网关那条分支已归档：
`docs/backup/by-change/gateway-caller-2026-12-15/`（`#424`）。
"""
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(V2, "turn"))
sys.path.insert(0, os.path.join(V2, "memory"))
sys.path.append(V2)

import extract as extract_mod  # noqa: E402
import turn  # noqa: E402
import settings as v2settings  # noqa: E402
from heart.legacy import TurnCore, now_iso  # noqa: E402

SOCK = os.getenv("V2_SOCK", os.path.join(V2, "state", "v2.sock"))
MAX_LINE = 64 * 1024

_LOCK = threading.Lock()
_PERSONA = None


_PERMIT = None


def _permit() -> str:
    """放行段（12-07）。网关那条路原来靠 aecot 的 r18 预设注入；gen 改直连以后就没了。"""
    global _PERMIT
    if os.getenv("V2_PERMIT", "0").strip() not in ("1", "true", "yes", "on"):
        return ""
    if _PERMIT is None:
        try:
            with open(os.getenv("V2_PERMIT_FILE",
                                os.path.join(V2, "prompts", "permit-r18.md")),
                      encoding="utf-8") as fh:
                _PERMIT = fh.read().strip()
        except OSError:
            _PERMIT = ""
    return _PERMIT


def _system() -> str:
    """人格 + 放行段。两个调用都走这里，免得只有一处带/不带。"""
    pe = _persona()
    pm = _permit()
    return pe + ("\n\n" + pm if pm else "")


def _persona() -> str:
    """她的人格文本。think 直连时要显式带——没有会话种子帮它记住自己是谁。"""
    global _PERSONA
    if _PERSONA is None:
        try:
            with open(v2settings.persona_path(), encoding="utf-8") as fh:
                _PERSONA = fh.read().strip()
        except OSError:
            _PERSONA = ""
    return _PERSONA


def _direct(kind, prompt):
    """直连：所有调用都显式带人格。

    12-03 发现：这里原来不带 system——于是她的 think 和生成成了"没有人格的模型"，
    口气变成通用陪聊（字数中位只有 33，旧链路 166）。直连没有别的地方会给人格。
    """
    import direct
    return direct.caller(kind, prompt, system=_system())


def _chat(messages, tools, tool_choice, timeout=None):
    """"想"可以中途伸手时用的那条：返回整个 message（带 tool_calls）。

    人格照带——她是在"想"，不是在做检索任务；不带人格的想会变成通用助手
    （`_direct` 那段记的 12-03 教训）。措辞补一句边界（`channel.CHANNEL_NOTE`）。
    timeout 由两通道按整轮剩余预算传下来（12-19）。
    """
    import direct
    import channel
    return direct.chat(channel.call_kind(tools), messages,
                       system=_system() + "\n\n" + channel.CHANNEL_NOTE,
                       tools=tools, tool_choice=tool_choice, timeout=timeout)


TRACE = os.getenv("V2_TRACE", os.path.join(V2, "state", "turns.jsonl"))
TRACE_MAX = 8 * 1024 * 1024


def _trace(r: dict, text: str) -> None:
    """把这一轮的骨头记一行：谁说的、她写了什么、记了什么账、报了哪些 flag。

    没有这一份，think 的输出就没有出口——`<记>` 写歪（`net_coerced`）、
    `<分寸>` 又在写台词（`echo_fen`）、账空转（`no_expect`）全都数不出来（N1 那几条）。
    只落骨架，不落建模时的正文；失败绝不影响说话。
    """
    try:
        try:
            if os.path.getsize(TRACE) > TRACE_MAX:
                os.replace(TRACE, TRACE + ".1")
        except OSError:
            pass
        row = {
            "ts": int(time.time()),
            "cid": r.get("cid"), "who": r.get("who"), "his": str(text)[:120],
            "name": r.get("name"), "fen": r.get("fen"),
            "expect": r.get("expect"), "n": len(r.get("messages") or []),
            "say": [str(m)[:200] for m in (r.get("messages") or [])],
            "flags": r.get("flags"), "charges": r.get("charges"),
            "ms": r.get("ms"), "fatal": r.get("fatal"),
        }
        with open(TRACE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  记日志不许弄坏一轮
        pass


def _run_turn(args: dict) -> dict:
    """真正跑一轮并留痕。TurnCore 和空 who 回退都走这里。"""
    cid = str(args.get("cid") or "").strip()
    text = str(args.get("text") or "").strip()
    who = str(args.get("who") or "").strip()
    opening = bool(args.get("opening"))
    caller = _direct

    def _extract(c, w):
        return extract_mod.run(c, _direct, _mem(), who=w)

    t0 = time.time()
    r = turn.run(cid, who, text, caller=caller, chat=_chat, dry=False, extract=_extract,
                 name=str(args.get("name") or ""), group=bool(args.get("group")),
                 opening=opening)
    r["server_ms"] = round((time.time() - t0) * 1000)
    _trace(r, text)
    return r


_CORE = TurnCore(_run_turn)


def _event_from_turn_args(cid: str, who: str, text: str, name: str,
                          group: bool, opening: bool) -> dict:
    """旧 args 入口归一成 heart 事件；这里不改变任何业务值。"""
    return {
        "v": 1,
        "id": "evt_" + uuid.uuid4().hex,
        "type": "chat.message",
        "time": now_iso(),
        "source": "server/turn",
        "session": {"id": cid, "kind": "group" if group else "private"},
        "actor": {"id": who, "kind": "member" if group else "owner"},
        "payload": {"text": text, "name": name, "opening": opening},
        "reply_to": None,
    }


def _run_turn_heart(args: dict) -> tuple[list, dict]:
    """原 args 入口先归一成事件，再经 heart.legacy.TurnCore 跑一轮。

    现役调用方都带 who；极旧/脚本调用可能留空。空 who 不满足契约的 actor.id，
    仍然走同一份 _run_turn，避免为了拆壳改变这条边界。
    """
    cid = str(args.get("cid") or "").strip()
    text = str(args.get("text") or "").strip()
    who = str(args.get("who") or "").strip()
    opening = bool(args.get("opening"))
    name = str(args.get("name") or "")
    group = bool(args.get("group"))
    if not who:
        return [], _run_turn({"cid": cid, "who": who, "text": text, "name": name,
                              "group": group, "opening": opening})
    event = _event_from_turn_args(cid, who, text, name, group, opening)
    intents, r = _CORE.run(event)
    if r is None:                              # chat.message 一定返回原结果
        raise RuntimeError("heart core returned no turn result")
    return intents, r


def do_turn(args: dict) -> dict:
    cid = str(args.get("cid") or "").strip()
    text = str(args.get("text") or "").strip()
    opening = bool(args.get("opening"))     # 她主动起话头：没有他那句话，text 可以为空
    if not cid:
        raise ValueError("cid is required")
    if not text and not opening:
        # 空消息（撤回、戳一戳这类事件）不是"一轮"：照常返回"这一轮不说"。
        # 以前这里抛 ValueError → 插件收到 TURN_FAILED → 整轮回退旧链路
        # 12-06 上午每来一条空事件，她下一句的口气就换成旧链路的（`#525`）。
        return {"messages": [], "silent": True, "expect": "", "name": "", "fen": "",
                "charges": {}, "ms": {}, "flags": {"skipped": "empty_text"},
                "fatal": None, "topic_end": False, "emoji": [], "server_ms": 0}
    _intents, r = _run_turn_heart(args)
    return {k: r.get(k) for k in ("messages", "expect", "silent", "topic_end", "emoji",
                                  "name", "fen", "charges", "ms", "flags", "fatal",
                                  "server_ms")}


def _mem():
    from client import MemorydClient
    return MemorydClient()


def last_user_at(cid: str) -> int:
    """v2 库里这个会话最后一条 user 原话的 at。主动闸门拿它算 idle，不读旧库。"""
    cid = str(cid or "").strip()
    if not cid:
        return 0
    db = os.getenv("V2_MEM_DB", os.path.join(V2, "memory", "state", "memories.db"))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
    try:
        row = con.execute(
            "SELECT MAX(at) FROM raw_msgs WHERE cid=? AND role='user'", (cid,)
        ).fetchone()
    finally:
        con.close()
    return int((row or [0])[0] or 0)


def handle(line: str) -> dict:
    try:
        req = json.loads(line)
    except ValueError:
        return {"ok": False, "error": {"code": "BAD_JSON", "message": "一行一个 JSON"}}
    op = str(req.get("op") or "")
    args = req.get("args") or {}
    try:
        if op == "health":
            return {"ok": True, "result": {"mode": "direct", "pid": os.getpid()}}
        if op == "last_user":
            return {"ok": True, "result": {"at": last_user_at(str(args.get("cid") or ""))}}
        if op == "route":
            import direct
            return {"ok": True, "result": direct.route_info()}
        if op == "heart.turn":
            with _LOCK:                      # 一次只跑一轮：她的会话经不起并发
                intents, r = _CORE.run(args)
                meta = None if r is None else {
                    k: r.get(k) for k in ("silent", "fatal", "expect", "name", "fen",
                                           "charges", "ms", "flags", "server_ms")
                }
                return {"ok": True, "result": {"intents": intents, "meta": meta}}
        if op == "turn":
            with _LOCK:                      # 一次只跑一轮：她的会话经不起并发
                return {"ok": True, "result": do_turn(args)}
        if op == "scene":
            name = str(args.get("name") or "").strip()
            with _LOCK:                      # 她的合思核心一次只跑一轮
                from scenes import run_scene
                return {"ok": True, "result": run_scene(name, args, chat=_chat)}
        return {"ok": False, "error": {"code": "UNKNOWN_OP", "message": f"no op {op}"}}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": {"code": "TURN_FAILED",
                                       "message": f"{type(exc).__name__}: {exc}"}}


def serve_one(conn):
    buf = b""
    try:
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                return
            buf += chunk
            if len(buf) > MAX_LINE:
                conn.sendall(b'{"ok":false,"error":{"code":"TOO_LONG"}}\n')
                return
        out = handle(buf.decode("utf-8", "replace").strip())
        conn.sendall((json.dumps(out, ensure_ascii=False) + "\n").encode())
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def main():
    os.makedirs(os.path.dirname(SOCK), exist_ok=True)
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o660)
    srv.listen(8)
    print(f"v2 server listening {SOCK}  caller=direct", flush=True)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=serve_one, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
