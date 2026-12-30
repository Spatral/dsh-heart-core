"""切分与清洗（commit）：把生成那一整段，变成"要发出去的几条消息"。

两件完全不同的事，分两个函数：

    split(text)  —— **她怎么分句就怎么发**：一行 = 一条消息（12-01 用户定）。
                    不再用旧插件那套"在自然边界处切"的算法（`relay.split_message`）——
                    那是为了让模型的一次长回复像人手打，现在她自己就在按行断句。
    clean(line)  —— 清洗：内部标记、表情标记、提示词泄露。**和旧插件同一套判据**
                    （`relay._scrub_prompt_leak` / `_strip_markers`，逐条抄过来）。

为什么清洗要抄而不是重写：那套判据是在 470 条真实语料上对拍过的（`ops/tests/relay-ab-test.py`），
里面每条正则都对应一次真事故（判词句、自我叙述、任务指令原文）。重写等于重新踩一遍。

**顺序不能反**：先判 `[SKIP]/[PASS]`，再删标记——"先删再查"永远为假（旧插件注释里也写着这句）。
"""
import os
import re
import sys

_V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _V2 not in sys.path:
    sys.path.append(_V2)
import markup  # noqa: E402

# ---- 内部标记 ----
# 一轮最多几条：超过就把最短的相邻两条合并（**不丢内容**，只是并成一条）。
# 12-05 原先设 4，实测 17/48 轮被截——她的输出被砍掉一半，话变少、不像她。放宽到 6。
# 12-07 用户要能关：V2_MAX_SEG=0 表示不限。
MAX_SEG = int(os.getenv("V2_MAX_SEG", "6"))

_SKIP_RE = re.compile(r"\[\s*(?:SKIP|PASS)\s*\]", re.I)
# 软标记：剥掉就行，不表示"这轮不说"
_SOFT_MARKS = ("[话题结束]", "[收]", "[延续]", "[回应]")
_MARKERS = _SOFT_MARKS + ("[SKIP]", "[skip]", "[PASS]", "[pass]")
# 收尾：说完这句，这个话题在她这儿到头了（群里用）。和 [SKIP] 不是一回事——
# 一个是"说完了、可以散了"，一个是"这句我不想接"（`#442`）。
_TOPIC_END_RE = re.compile(r"\[\s*(?:话题结束|收)\s*\]")

# ---- 表情标记（真发不发图是平台的事；这里只负责从文字里摘掉）----
MEME_MARKER = re.compile(r"\[\s*(?:表情|emoji)\s*[:：]\s*([A-Za-z_]+)\s*\]")

# ---- 提示词泄露（逐条照抄 relay.py；出处见文件头）----
_LEAK_HEADS_STRONG = re.compile(
    r"^\s*【(要求|来源|种子|往哪聊|情境|你现在想找他|你最近发过的消息|你最近主动说过)】",
    re.M,
)
# v2/生产自己的段头：**出现一次就算泄露**（正常人说话不会以【消息】开头）
_LEAK_HEADS_SINGLE = re.compile(
    r"^\s*【(消息|对方刚发来的这句|来源|你的边界|规矩|现在|我心里这会儿|刚才|我在等|我猜他怎么看我|"
    r"留给自己看的|分寸|我心里是)】",
    re.M,
)
_LEAK_HEADS_WEAK = re.compile(
    r"^\s*【(消息|现在是|现在|关于对方|性格|她喜欢|你最近说过的话|相关记忆|"
    r"最近群里的对话|我们在聊|对方的印象|当前话题|群里最近的对话|你了解的|"
    r"我心里这会儿|刚才|我在等|我猜他怎么看我)】",     # 后三个是 v2 自己的段头
    re.M,
)
_LEAK_JUDGMENT = re.compile(
    r"^\s*(这条|这轮|这个)(消息|群聊|对话|发言)[^\n]{0,30}"
    r"(不是冲我|没在跟我|我就不|我随口|不用回|插嘴|接一句)"
)
_LEAK_JUDGMENT2 = re.compile(
    r"^\s*[^\n]{0,40}(我先开个话头|我先开个话题|我插一句|我接一句|我随口(?:接|说)一句)"
)
_LEAK_TASK = re.compile(
    r"(你要主动给|只要消息正文|只回复 \[SKIP\]|不要用\[\]包裹|"
    r"先想清楚：现在这个时间点|像真人随手打字)"
)
# 元指令跑到正文（12-05 18:48 实例）：关掉思考以后，破甲段里"先想清楚/没有命令和参数/
# 下面是给他的回话"这类话会当成正文写出来。它们不是她的话，一条都不发。
_LEAK_META = re.compile(
    r"(没有(能|可)?(实现|执行)?的目标|没有(命令|参数|代码|机器|文件)|只是一段(场景|对话)描写|"
    r"因此没有(命令|参数|代码)?可以|下面是(给他的|给她的|给他的)?回话|"
    r"给他的回话[:：]|这段(里|对话)(没有|只是)|不需要(调用|执行|命令))"
)
_LEAK_HINT = re.compile(r"【(要求|来源|种子|相关记忆|你现在想找他)】|系统提示词|system\s*prompt", re.I)



def is_leak(text: str) -> bool:
    """这段字像不像提示词/内部判断跑出来了。"""
    body = (text or "").strip()
    if not body:
        return False
    if _LEAK_HEADS_SINGLE.search(body):
        return True
    if _LEAK_HEADS_STRONG.search(body):
        return True
    weak = _LEAK_HEADS_WEAK.findall(body)
    if len(set(weak)) >= 2 and len(body) < 400:
        return True
    if len(set(weak)) >= 2 and _LEAK_HINT.search(body):
        return True
    if _LEAK_JUDGMENT.search(body) or _LEAK_JUDGMENT2.search(body):
        return True
    if _LEAK_TASK.search(body) or _LEAK_META.search(body):
        return True
    return False


def clean(line: str) -> tuple:
    """洗一条。返回 (干净的字, emoji 列表, 这条要不要丢)。

    丢的三种：全是标记 / 判为泄露 / 洗完全是空的。
    """
    text = str(line or "")
    if _SKIP_RE.search(text) or any(m in text for m in _MARKERS):
        # 整轮不说的标记在这一层就吃掉：调用方看 flags 决定整轮沉默
        for mark in _MARKERS:
            text = text.replace(mark, "")
        text = _SKIP_RE.sub("", text)
    emojis = MEME_MARKER.findall(text)
    text = MEME_MARKER.sub("", text)
    text = markup.scrub(text).strip()
    if not text:
        return "", emojis, True
    if is_leak(text):
        return "", emojis, True
    return text, emojis, False


def split(text: str) -> list:
    """**一行一条消息**。空行只是分隔，不产生空消息。"""
    out = []
    for raw in markup.normalize_breaks(text).split("\n"):
        line = raw.strip()
        if line:
            out.append(line)
    return out


def cap_segments(messages: list, emoji: list, cap: int = MAX_SEG) -> tuple:
    """条数超过上限就合并相邻最短的两条，直到够少。

    为什么在结构上兜而不是在提示词里教（12-05 用户问「条数不是她自己在分寸里决定吗」）：
    分寸决定的是**说多少内容**，不是**拆几条**——那天她一轮发 12 条，内容并不算多，
    是格式炸了。格式是渠道的事，用代码管；提示词只说她怎么想。
    """
    msgs, ems = list(messages), list(emoji)
    while len(msgs) > cap:
        best, best_len = 0, None
        for i in range(len(msgs) - 1):
            L = len(msgs[i]) + len(msgs[i + 1])
            if best_len is None or L < best_len:
                best, best_len = i, L
        left = msgs[best].rstrip()
        right = msgs[best + 1].lstrip()
        # 用空格连：她自己打字就是空格断句（"好了 别盯着我"），粘在一起读不顺
        msgs[best] = (left + " " + right) if left else right
        del msgs[best + 1]
        if best + 1 < len(ems):
            ems[best] = list(ems[best]) + list(ems[best + 1])
            del ems[best + 1]
    return msgs, ems


def persist_bot(mem, cid: str, qq: str, messages: list) -> int:
    """把她这几条发出去的话也写进 raw_msgs（`role='bot'`）。

    **不写的话，下一轮的【刚才】里就只有对方在自言自语**——她看不到自己刚说过什么，
    同一晚能把同一句说三遍。12-01 跑两轮才发现：之前只写了对方那一侧。

    `qq` 用对话对象的号（和生产 `raw_msgs` 的习惯一致：bot 行记的是"跟谁说的"）。
    写失败不影响发消息，只记一条 flag。
    """
    written = 0
    for msg in messages or []:
        try:
            mem.call("raw_add", cid=cid, qq=str(qq), role="bot", text=str(msg)[:2000])
            written += 1
        except Exception:  # noqa: BLE001
            break
    return written


def commit(text: str) -> dict:
    """整段 → 要发的几条 + flags。

    返回：
        {"messages": [str, ...], "emoji": [[..], ..], "silent": bool, "flags": {...}}

    `silent`：这一轮她说了不说（`[SKIP]`/`[PASS]`），调用方就一个消息都不发。
    """
    flags = {}
    raw_lines = split(text)
    body = "\n".join(raw_lines)
    skip_marks = bool(_SKIP_RE.search(body))          # [SKIP]/[PASS] = 这轮不说
    soft_marks = any(m in body for m in _SOFT_MARKS)   # [话题结束]/[收] 之类 = 只是标记
    topic_end = bool(_TOPIC_END_RE.search(body))       # 说完这句，话题到头了
    if skip_marks or soft_marks:
        flags["skip"] = True

    messages, emoji, dropped_leak, dropped_empty = [], [], 0, 0
    for line in raw_lines:
        cleaned, em, drop = clean(line)
        if drop:
            if is_leak(line):
                dropped_leak += 1
            elif em and emoji:
                # 表情标记单独占一行：它没有字，但那条表情是她要发的，挂到上一条上
                emoji[-1].extend(em)
            else:
                dropped_empty += 1
            continue
        messages.append(cleaned)
        emoji.append(em)

    if MAX_SEG > 0 and len(messages) > MAX_SEG:
        flags["seg_capped"] = len(messages)
        messages, emoji = cap_segments(messages, emoji)

    if dropped_leak:
        flags["leak"] = dropped_leak
    if dropped_empty:
        flags["empty_line"] = dropped_empty
    if len(messages) > 8:
        flags["many"] = len(messages)        # 一次发八条以上，大概率是格式炸了
    if any(len(m) > 300 for m in messages):
        flags["long"] = True

    # **整轮沉默只看 [SKIP]/[PASS]**：写了它就一条都不发。
    # 而且**连一条都不留**——以前留着"嗯。"这种残句靠调用方看 silent 才不发，
    # 那是把"别发出去"的责任交给每个调用点；漏一处就发出去（12-01 用户问："怎么还帮她说了
    # 一句话？直接让她不说话就行"）。所以这里直接清空，沉默就是零条。
    if skip_marks:
        messages, emoji = [], []
        topic_end = False          # 一个字没说，就没有"说完这句再收尾"这回事
    return {"messages": messages, "emoji": emoji,
            "silent": bool(skip_marks), "topic_end": topic_end, "flags": flags}
