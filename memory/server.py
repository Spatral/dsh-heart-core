"""memoryd 本体：一个 UDS 上的 JSON line 服务。

它只做三件事：接连接、把请求交给 store、把结果写回去。
业务判断（记什么、什么时候忘）不在这里 —— 这里连"她"这个词都不该出现。
"""
import os
import signal
import socketserver
import sys
import threading
import time
import traceback

import config
import dbinit
import proto
from log import log
import inject as INJECT
import surface as SURFACE
from inject import InjectError
import associate as ASSOC
import sweep as SWEEP
from store import Store, StoreError

STARTED = time.time()
STORE = Store()


def _with_con(fn):
    """短连接：用完就关。history 这批 op 每次只碰一两行，不值得长连接。

    必须显式 commit：`Store` 里那些方法靠 `with con:` 提交，这里是裸连接，
    忘了 commit 就是"写进去了但读不到"（2026-11-22 冒烟时撞到）。
    """
    con = STORE.connect()
    try:
        out = fn(con)
        con.commit()
        return out
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def dispatch(op: str, args: dict) -> dict:
    if op == "health":
        result = STORE.health()
        result.update(
            {
                "pid": os.getpid(),
                "uptime_s": round(time.time() - STARTED, 1),
                "socket": config.SOCKET_PATH,
                "ops": list(proto.OPS),
                "planned": list(proto.PLANNED),
            }
        )
        return result
    if op == "surface":
        return SURFACE.select(
            STORE,
            cid=str(args.get("cid") or ""),
            who=str(args.get("who") or ""),
            his_text=str(args.get("his_text") or ""),
            her_text=str(args.get("her_text") or ""),
            query=str(args.get("query") or ""),
            limit=int(args.get("limit") or 3),
            skip_ids=args.get("skip_ids") or [],
            now=args.get("now") or None,
            write_state=bool(args.get("write_state", True)),
        )
    if op == "recall":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise proto.ProtocolError("BAD_ARGS", "query is required")
        items = STORE.recall(
            query,
            k=args.get("k", 8),
            user_qq=args.get("user_qq") or None,
            scope=args.get("scope") or None,
            since=args.get("since") or None,
            until=args.get("until") or None,
            vector=bool(args.get("vector")),
            type_=str(args.get("type") or "").strip() or None,
        )
        return {"items": items, "count": len(items)}
    if op == "reinforce":
        ids = args.get("ids")
        if not isinstance(ids, list):
            raise proto.ProtocolError("BAD_ARGS", "ids must be a list")
        return STORE.reinforce([str(x) for x in ids if str(x).strip()])
    if op == "raw_delete":
        return {"deleted": STORE.raw_delete(list(args.get("ids") or []))}
    if op == "raw_search":
        return {"items": STORE.raw_search(
            str(args.get("cid") or ""),
            str(args.get("query") or ""),
            since=args.get("since") or None,
            until=args.get("until") or None,
            k=args.get("k", 3),
            # 12-13：按时间窗整段取（她问"那句"时指代词检索不到）
            by_time=bool(args.get("by_time")),
        )}
    if op == "remember":
        mem_id = STORE.remember(
            text=args.get("text", ""),
            type_=args.get("type") or "事件",
            scope=args.get("scope") or "public",
            user_qq=str(args.get("user_qq") or ""),
            tags=str(args.get("tags") or ""),
            predict=str(args.get("predict") or ""),
            # 梦记忆自带寿命：`S0×冲击/6`（满格正好一半，`#452`）。不给就走老规矩。
            s_days=(None if args.get("s_days") is None else float(args.get("s_days"))),
        )
        return {"id": mem_id}
    if op == "see":
        ep_id = STORE.see(
            text=str(args.get("text") or ""),
            feeling=str(args.get("feeling") or ""),
            mood_tag=str(args.get("mood_tag") or ""),
            source=str(args.get("source") or "见闻"),
            cid=str(args.get("cid") or "heart:self"),
            # at：这条事发生的时刻。store.see 早就有这个参数，server 一直没转发，
            # 于是日记总是以"同步那一刻"入库（2026-11-19 撞到，见 ops.db #158）
            at=int(args["at"]) if args.get("at") else None,
        )
        return {"id": ep_id}
    if op == "turn":
        row_id = STORE.turn(
            cid=str(args.get("cid") or ""),
            who=str(args.get("who") or "user"),
            text=str(args.get("text") or ""),
        )
        return {"id": row_id}
    if op == "episode_open":
        fields = args.get("fields")
        if not isinstance(fields, dict):
            raise proto.ProtocolError("BAD_ARGS", "fields must be an object")
        return {"id": STORE.episode_open(fields)}
    if op == "raw_add":
        return STORE.raw_add(
            cid=str(args.get("cid") or ""),
            qq=str(args.get("qq") or ""),
            role=str(args.get("role") or "user"),
            text=str(args.get("text") or ""),
            # 群里多人：发言人名字只用来渲染【刚才】，默认空（私聊不需要）
            name=str(args.get("name") or ""),
        )
    if op == "expect_list":
        return STORE.expect_list(
            limit=int(args.get("limit") or 1),
            user_qq=str(args.get("user_qq") or ""),
        )
    if op == "expect_open":
        return STORE.expect_open(
            user_qq=str(args.get("user_qq") or ""),
            want=str(args.get("want") or ""),
            predict=str(args.get("predict") or ""),
            scope=str(args.get("scope") or "private"),
            cid=str(args.get("cid") or ""),
            anchor=str(args.get("anchor") or ""),
            his=str(args.get("his") or ""),
            when_ts=int(args.get("when_ts") or 0),
            impact=int(args.get("impact") or 0),
        )
    if op == "expect_close":
        return STORE.expect_close(
            str(args.get("id") or ""),
            outcome=str(args.get("outcome") or ""),
            surprise=str(args.get("surprise") or ""),
            actual=str(args.get("actual") or ""),
            feeling=str(args.get("feeling") or ""),
            cid=str(args.get("cid") or ""),
            qq=str(args.get("qq") or ""),
            summary=str(args.get("summary") or ""),
            impact=int(args.get("impact") or 0),
        )
    if op == "associate":
        def _assoc(con):
            return ASSOC.run(
                con,
                seed_kind=str(args.get("seed_kind") or ""),
                seed_id=str(args.get("seed_id") or ""),
                cid=str(args.get("cid") or ""),
                query=str(args.get("query") or ""),
                hops=int(args.get("hops") or 1),
                budget=int(args.get("budget") or 8),
                rand_seed=args.get("rand_seed"),
                reinforce=bool(args.get("reinforce")),
            )
        return _with_con(_assoc)
    if op == "links_neighbors":
        return STORE.links_neighbors(
            str(args.get("kind") or ""),
            str(args.get("id") or ""),
            limit=int(args.get("limit") or 50),
        )
    if op in ("mem_retire", "mem_restore", "mem_delete", "mem_purge", "mem_link",
              "raw_prune", "entity_upsert", "entity_set", "entity_merge"):
        STORE.require_write()
        if op == "mem_retire":
            return {"retired": STORE.mem_retire(list(args.get("ids") or []))}
        if op == "mem_restore":
            return {"restored": STORE.mem_restore(str(args.get("id") or ""))}
        if op == "mem_delete":
            return {"deleted": STORE.mem_delete(str(args.get("id") or ""))}
        if op == "mem_purge":
            return {"purged": STORE.mem_purge(int(args.get("days") or 30))}
        if op == "mem_link":
            return {"linked": STORE.mem_link(list(args.get("links") or []))}
        if op == "raw_prune":
            return {"pruned": STORE.raw_prune(int(args.get("days") or 30))}
        if op == "entity_upsert":
            return {"id": STORE.entity_upsert(
                eid=str(args.get("eid") or ""),
                kind=str(args.get("kind") or ""),
                name=str(args.get("name") or ""),
                summary=str(args.get("summary") or ""),
                embedding=args.get("embedding"),
            )}
        if op == "entity_set":
            return {"updated": STORE.entity_set(
                str(args.get("id") or ""),
                summary=args.get("summary"),
                embedding=args.get("embedding"),
                pending=args.get("pending"),
                # 镜像那一句（夜里做梦时整句重写，`#444`）
                mirror_text=args.get("mirror_text"),
            )}
        return {"merged": STORE.entity_merge(
            str(args.get("keep_id") or ""),
            list(args.get("drop_ids") or []),
            summary=str(args.get("summary") or ""),
        )}
    if op == "strength_sweep":
        apply = bool(args.get("apply"))
        if apply:
            STORE.require_write()

        def _sweep(con):
            stats = SWEEP.run(con, apply=apply)
            if apply:  # 补新行是写操作，dry 就不做
                stats["added_columns"] = SWEEP.ensure_columns(con)
                stats["backfilled"] = SWEEP.backfill(con, time.time())
            return stats

        return _with_con(_sweep)
    if op == "gate_put":
        key = args.get("key")
        if not isinstance(key, str) or not key.strip():
            raise proto.ProtocolError("BAD_ARGS", "key is required")
        val = args.get("val")
        if not isinstance(val, str):
            raise proto.ProtocolError("BAD_ARGS", "val must be a string")
        return {"written": STORE.gate_put(key, val, ttl_s=int(args.get("ttl_s") or 0))}
    if op == "gate_get":
        key = args.get("key")
        if not isinstance(key, str) or not key.strip():
            raise proto.ProtocolError("BAD_ARGS", "key is required")
        return {"val": STORE.gate_get(key)}
    if op in ("affect_turn", "extract"):
        # 12-01 拔掉：这两个 op 原本是「旧插件借 memoryd 干活」的桥（把旧插件当库加载）。
        # 新链路不用它们——`affect_turn` 记的是身体/好感（新系统没有身体层，`#403`），
        # episode 提炼由 `memory/extract.py` 自己做（1.b）。实现留在 `legacy/` 里备查。
        raise proto.ProtocolError("GONE", f"{op} 已下线，见 memory/legacy/README.md")
    if op == "inject":
        name = args.get("block")
        if not isinstance(name, str) or not name.strip():
            raise proto.ProtocolError("BAD_ARGS", "block is required")
        cid = args.get("cid")
        if not isinstance(cid, str) or not cid.strip():
            raise proto.ProtocolError("BAD_ARGS", "cid is required")
        text = str(args.get("text") or "")
        who = str(args.get("who") or "")
        hours = args.get("hours")
        groups = args.get("groups")
        out, _extra = INJECT.render_meta(
            name, cid, text,
            hours=float(hours) if hours else None,
            groups=[str(g) for g in groups] if isinstance(groups, list) else None,
            who=who,
        )
        return {"block": name, "text": out, "chars": len(out)}
    raise proto.ProtocolError("UNKNOWN_OP", f"unknown op '{op}'")


class ClientGone(Exception):
    """对面已经走了。不是错误，直接收工。"""


class Handler(socketserver.StreamRequestHandler):
    # 空闲 5 分钟就断：B1 的客户端都是一问一答，长命连接留给以后
    timeout = 300

    def handle(self) -> None:
        while True:
            try:
                line = self.rfile.readline(config.MAX_LINE + 1)
            except (TimeoutError, OSError):
                return
            if not line:
                return
            if len(line) > config.MAX_LINE:
                if not self._send(proto.err(None, "TOO_LONG", f"request line exceeds {config.MAX_LINE} bytes")):
                    return
                continue
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            if not self._handle_line(text):
                return

    def _handle_line(self, text: str) -> bool:
        raw_id = None
        try:
            raw_id, op, args = proto.parse(text)
            payload = proto.ok(raw_id, dispatch(op, args))
        except proto.ProtocolError as exc:
            payload = proto.err(raw_id, exc.code, exc.message)
        except StoreError as exc:
            payload = proto.err(raw_id, exc.code, exc.message)
        except InjectError as exc:
            payload = proto.err(raw_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            log(
                "error",
                "dispatch failed",
                op=text[:80],
                error=f"{type(exc).__name__}: {exc}",
                trace=traceback.format_exc(limit=3),
            )
            payload = proto.err(raw_id, "INTERNAL", f"{type(exc).__name__}: {exc}")
        return self._send(payload)

    def _send(self, payload: bytes) -> bool:
        try:
            self.wfile.write(payload)
            self.wfile.flush()
            return True
        except OSError:
            return False


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    try:
        created = dbinit.ensure(config.DB_PATH)
    except Exception as exc:  # noqa: BLE001
        log("error", "db init failed", db=config.DB_PATH,
            error=f"{type(exc).__name__}: {exc}")
        return 1
    if created:
        log("info", "db initialized", db=config.DB_PATH)
    os.makedirs(os.path.dirname(config.SOCKET_PATH), exist_ok=True)
    try:
        os.unlink(config.SOCKET_PATH)
    except FileNotFoundError:
        pass

    STORE.graph_ensure()   # 建图、补 entities 的 S/S_at；幂等，只写一次
    server = Server(config.SOCKET_PATH, Handler)
    os.chmod(config.SOCKET_PATH, config.SOCKET_MODE)
    log(
        "info",
        "memoryd ready",
        socket=config.SOCKET_PATH,
        db=config.DB_PATH,
        write=config.WRITE,
        mode=oct(config.SOCKET_MODE),
    )

    def stop(*_args) -> None:
        log("info", "shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        try:
            os.unlink(config.SOCKET_PATH)
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
