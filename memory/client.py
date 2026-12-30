"""memoryd 的客户端：一问一答。给她、给插件、也给我用。

用法：
    python3 client.py health
    python3 client.py recall 打工人 --k 5
    python3 client.py remember --scope public --type 事件 "一句事"

代码里：
    from client import MemorydClient
    c = MemorydClient()
    c.call("recall", query="打工人", k=5)
"""
import argparse
import json
import socket
import sys

import config


class MemorydError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class MemorydClient:
    def __init__(self, socket_path: str | None = None, timeout: float = 10.0):
        self.socket_path = socket_path or config.SOCKET_PATH
        self.timeout = timeout

    def call(self, op: str, **args) -> dict:
        return self.call_raw({"op": op, "args": args})

    def call_raw(self, request: dict) -> dict:
        request.setdefault("id", 1)
        line = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout)
            try:
                sock.connect(self.socket_path)
            except OSError as exc:
                raise MemorydError("UNAVAILABLE", f"连不上 {self.socket_path}: {exc.strerror or exc}")
            sock.sendall(line)
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf.strip():
            raise MemorydError("NO_REPLY", "memoryd 没回话")
        reply = json.loads(buf.decode("utf-8", "replace"))
        if not reply.get("ok"):
            error = reply.get("error") or {}
            raise MemorydError(error.get("code", "UNKNOWN"), error.get("message", ""))
        return reply.get("result") or {}

    def health(self) -> dict:
        return self.call("health")

    def recall(self, query: str, k: int = 8, **kw) -> list[dict]:
        return self.call("recall", query=query, k=k, **kw).get("items") or []


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("op", nargs="?", default="health")
    parser.add_argument("text", nargs="*", help="recall 的查询，或 remember 的正文")
    parser.add_argument("--k", type=int, default=8)
    parser.add_argument("--scope", default="public")
    parser.add_argument("--type", dest="type_", default="事件")
    parser.add_argument("--socket", dest="socket_path", default=None)
    args = parser.parse_args()

    client = MemorydClient(args.socket_path)
    text = " ".join(args.text).strip()
    try:
        if args.op == "recall":
            result = client.call("recall", query=text, k=args.k)
        elif args.op == "remember":
            result = client.call("remember", text=text, scope=args.scope, type=args.type_)
        else:
            result = client.call(args.op)
    except MemorydError as exc:
        print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
