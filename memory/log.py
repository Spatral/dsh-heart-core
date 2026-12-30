"""日志：一行一个 JSON 到 stderr，systemd 收进 journal（和网关/守护进程一个样子）。"""
import json
import sys
import time


def log(level: str, msg: str, **fields) -> None:
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z", "level": level, "msg": msg}
    row.update(fields)
    try:
        sys.stderr.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
