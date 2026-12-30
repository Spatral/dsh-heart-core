"""v2 服务的客户端：插件那边用它发一轮、收几条。

    from client import V2Client
    r = V2Client().turn(cid=..., who=..., text=...)
    r["messages"]   # 要发的几条（已经切好、洗干净）
    r["silent"]     # True = 这一轮她不说

协议跟 memoryd 一样：一行 JSON 进出。连不上/超时 → 抛 `V2Error`，调用方回退旧链路。
"""
import json
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
SOCK = os.getenv("V2_SOCK", os.path.join(V2, "state", "v2.sock"))


class V2Error(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class V2Client:
    def __init__(self, sock: str = "", timeout: float = 180.0):
        self.sock_path = sock or SOCK
        self.timeout = timeout

    def call(self, op: str, **args) -> dict:
        line = (json.dumps({"op": op, "args": args}, ensure_ascii=False) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(self.timeout)
            try:
                s.connect(self.sock_path)
            except OSError as exc:
                raise V2Error("UNAVAILABLE", f"连不上 {self.sock_path}: {exc.strerror or exc}")
            s.sendall(line)
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf.strip():
            raise V2Error("NO_REPLY", "v2 没回话")
        reply = json.loads(buf.decode("utf-8", "replace"))
        if not reply.get("ok"):
            err = reply.get("error") or {}
            raise V2Error(err.get("code", "UNKNOWN"), err.get("message", ""))
        return reply.get("result") or {}

    def turn(self, cid: str, who: str, text: str, caller: str = "") -> dict:
        args = {"cid": cid, "who": who, "text": text}
        if caller:
            args["caller"] = caller
        return self.call("turn", **args)


if __name__ == "__main__":
    text = sys.argv[1] if len(sys.argv) > 1 else "在干嘛"
    cid = sys.argv[2] if len(sys.argv) > 2 else "用户:FriendMessage:YOUR_OWNER_QQ"
    who = sys.argv[3] if len(sys.argv) > 3 else "YOUR_OWNER_QQ"
    r = V2Client().turn(cid, who, text)
    print(json.dumps(r, ensure_ascii=False, indent=1))
