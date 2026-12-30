"""memory2 的配置：只有环境变量和默认值，没有逻辑。

memory2 = memoryd 的一份拷贝，用来做**全新实现**（记忆图 + 新情感系统的接口）。
它有自己的 state 目录、自己的 socket、自己的库：**不和 memoryd 共用一个文件**，
否则又回到两个写者写同一个库。老库只读，切过来之前 memoryd 照旧在跑。
"""
import os

# 位置跟着文件走，不写死：这套东西整体可以搬（11-30 从 $EXTERNAL_ROOT/memory2 搬进
# $HEART_ROOT/v2/memory，写死的路径就是那次剩下的麻烦）。
BASE = os.path.dirname(os.path.abspath(__file__))

STATE_DIR = os.getenv("MEMORYD_STATE", os.path.join(BASE, "state"))
SOCKET_PATH = os.getenv("MEMORYD_SOCK", os.path.join(STATE_DIR, "memory2.sock"))
SOCKET_MODE = int(os.getenv("MEMORYD_SOCK_MODE", "660"), 8)

DEFAULT_DB = os.path.join(STATE_DIR, "memories.db")
DB_PATH = os.getenv("MEM_DB", DEFAULT_DB)

# 0 = 只读（默认）；1 = 允许写库。memory2 先只读跑通读侧，再开写。
WRITE = os.getenv("MEMORYD_WRITE", "0").strip().lower() in {"1", "true", "yes", "on"}

# 一行请求的上限，防止有人灌垃圾把内存吃光
MAX_LINE = int(os.getenv("MEMORYD_MAX_LINE", str(64 * 1024)))
BUSY_TIMEOUT_MS = int(os.getenv("MEMORYD_BUSY_TIMEOUT_MS", "5000"))
RECALL_LIMIT_MAX = int(os.getenv("MEMORYD_RECALL_MAX", "50"))
