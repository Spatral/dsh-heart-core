#!/usr/bin/env python3
import json, os, socket, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT = os.getenv("V2_SOCK", str(HERE.parent / "state" / "v2.sock"))
path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        s.connect(path)
        s.sendall(b'{"op":"health"}\n')
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    sys.exit(0 if json.loads(data or b"{}").get("ok") else 1)
except Exception:
    sys.exit(1)
