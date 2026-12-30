"""中文二元组：绕开 FTS5 对中文不分词的缺陷。

抄自 `astrbot_plugin_dsh_memory/main.py:150`（`_bigrams`），一字未改语义：
写索引和查索引必须是同一套切法，否则召回静默为空。

- 写端：`_bigrams("判断 理由 标签")` —— 全切
- 查端：`_bigrams(query, drop_stopwords=True)` —— 先把"你还记得…吗"这类虚词去掉，
  不然整句按 AND 匹配，一个虚词没命中就全查不到。
"""
import re

_QUERY_STOPWORDS = set("你我他她的了吗呢啊吧呀是在有和就都也这那个些什么怎么样请问一下帮还记")


def bigrams(text: str, drop_stopwords: bool = False) -> str:
    raw = text or ""
    cleaned = _clean(raw if not drop_stopwords else "".join(
        ch for ch in raw if ch not in _QUERY_STOPWORDS))
    if drop_stopwords and len(cleaned) < 2:
        # 去掉虚词只剩一个字（"你怎么这么黏" → "黏"）：这时再按虚词去就永远查不到，
        # 退回不去虚词的切法，至少还能撞上"怎么"这类二元组
        cleaned = _clean(raw)
    return " ".join(cleaned[i : i + 2] for i in range(max(0, len(cleaned) - 1)))


def _clean(text: str) -> str:
    return re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", text)
