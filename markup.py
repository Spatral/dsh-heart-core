"""输出的模型标记清理：gen 和 commit 共用一份。

12-24 实例（#725）：她输出「（又靠回去，声音低了些）</br>……你先说说」，模型把换行
写成 HTML 标签，旧清洗只剥 <说>/<想> 那套固定标签，于是 </br> 原样进了 QQ。

只清"模型标记"，不动她的正文：
  <br> / </br> / <br/>  → 换行（她自己用换行分条，交给 commit.split 分气泡）
  旧格式标签 <说> </说> 等 → 剥（原来 gen / commit 各有一条同样的正则）
  其余 HTML 标签（<p>、</span>、<span class="x">）→ 剥
  模型控制 token（<｜...｜> / <|...|>）→ 剥
普通的 <3、比较符号之类不碰。
"""
import re

BR = re.compile(r"<\s*/?\s*br\s*/?\s*>", re.I)
OLD_TAG = re.compile(r"<\s*/?\s*(?:说|期|想|名|要|记)\s*>")
_TAG_NAME = r"[A-Za-z][A-Za-z0-9:-]*"
_ATTR = r"""\s+[A-Za-z_:][A-Za-z0-9_:.\-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?"""
HTML_TAG = re.compile(r"<\s*/?\s*" + _TAG_NAME + r"(?:" + _ATTR + r")*\s*/?\s*>")
CTRL_TOKEN = re.compile(r"<\s*[|｜][^<>\n]{0,60}[|｜]\s*>")


def normalize_breaks(text: str) -> str:
    """把 <br> 类标签换成真换行（在按行分条之前调用）。"""
    return BR.sub("\n", str(text or ""))


def scrub(text: str) -> str:
    """清掉所有模型标记（br 先归一成换行，其余剥掉）。"""
    s = normalize_breaks(text)
    s = OLD_TAG.sub("", s)
    s = HTML_TAG.sub("", s)
    s = CTRL_TOKEN.sub("", s)
    return s
