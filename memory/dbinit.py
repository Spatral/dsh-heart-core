"""空的记忆库初始化：只在库里还没有任何表时建 schema。"""
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(HERE, "schema.sql")
REQUIRED = ("memories", "raw_msgs", "episodes", "entities", "links")


def _has_schema(path: str) -> bool:
    if not os.path.exists(path):
        return False
    con = sqlite3.connect(path)
    try:
        names = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        return bool(names & set(REQUIRED))
    finally:
        con.close()


def ensure(path: str) -> bool:
    """没有库/空库就建；已有表的库不碰。返回是否新建。"""
    if _has_schema(path):
        return False
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(SCHEMA, encoding="utf-8") as fh:
        sql = fh.read()
    con = sqlite3.connect(path)
    try:
        con.executescript(sql)
        con.commit()
    finally:
        con.close()
    return True
