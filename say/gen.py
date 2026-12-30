"""生成模块（say）：第二次调用。把已经想清楚的事，说成她会说的话。

契约：`docs/ops/notes/生成-2026-11-27.md`（这份代码照着它写）。

    spec(name, fen, mirror)  —— 这一轮拼在她 message 后面的那段
    parse(text)              —— 把一次输出切成「话」和「期待」

**输出格式（12-01 改）**：不要 `<说></说>` 那种标签——对模型来说要把整段话包起来，
难度偏高（实测会漏闭合、把两块粘在一起）。现在改成：

    打出去的字，直接写，放最前面，一句一行。
    ……
    这句话的期待：对方大概会说好，然后接着忙

说的话就是正文，期待是**最后一行**带固定前缀的那一句。没有期待就没有那一行。

**它只做一件带判断的事**：该不该说、怎么说。别的都不判——对方答没答、多大冲击、
情绪叫什么，都是 think 的产物。

两条硬约束：

1. **历史走主线原话**（12-21 改）：`speak` 每次从 `raw_msgs` 重放本场原话成
   role messages（见 `situation/scene_flow.py`）；不再挂 DSH 会话。
   不要搬 `felt`/`recall` 的工具回执——那是潜意识的账，不该进说的上下文。
2. **不搬 `<想>`、不搬账**：五段是 think 给自己留的账，读了它会照着翻译；
   账（【我在等】）会把等待说成台词——那件事已经被 `<分寸>` 压成一句了。
"""
import json
import os
import re
import sys

_V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _V2 not in sys.path:
    sys.path.append(_V2)
import markup  # noqa: E402

SAY_CAP = 0            # 0 = 不截（12-07 用户定）。以前 600，超了从中间切，句子会断
LONG_MSG_WARN = 300    # 超过这个字数只记 flag，不拦（commit 那边 `long`）
EXPECT_CAP = 120

ECHO_N = 8             # 8 字连续相同算照抄

# 她能不能写表情标记、写哪几个——**这是 astrbot 那边的词表，不是我们编的**。
# 12-01 查过：`/opt/dsh-meme` 不存在，所以生产里这些标记会被剥掉、不发图；
# 词表仍然要告诉她，否则她会写出不存在的词（会变成方括号文字发出去）。
# 以后接回图库时，这一份要跟图库目录名对一次。
EMOJI_WORDS = ("happy angry baka confused daily fool givemoney sad see shy like meow "
               "morning sigh sleep surprised work color cpu")

# ---------------------------------------------------------------- 提示词

_RULES = """按它说，别解释，也别原样搬进去。想说还是想藏、绕不绕，开口的时候自己定；
处境是给我自己看的，不是台词。
想要的时候可以直接向他讨——娇一点、黏一点都行，说出口的讨不丢人。

说的话直接写，前面不加"我说"、不加标记。
指那个地方统一写「小穴」——不用「下面」「那里」「腿间」这类代称。
可以写 [表情:happy] [动态:xxx] [SKIP] [PASS]；表情词只能是：""" + EMOJI_WORDS + """，别的写法会变成方括号文字发出去。"""

# 主动开口（12-02）：处境里没有「对方刚发来的这句」，起头的由头得她自己挑一个。
_OPENING = """【怎么起】
这会儿还没有人跟我说话——我发出去的这句是**先开口**，不是接话。
现在没人在我跟前；【上一场】和回忆里的姿势、位置、动作都已经过去，不是现在，别接着演成眼前的事。
别写成"你这话头""刚刚那句"这种像是在应他。
第一句往往是绕的：问他在干嘛、先说件小事、或者怼他一句。想亲近不直说。
由头只用一个。两三条就打住，别铺成一封长信，别解释为什么找他。
没有由头、或者这会儿不想打扰：整条只写 [SKIP]，别的字一个都不要。"""

_PAREN = """【括号】
（）里只写动作和身体：偏头、按住手这类小动作也算，不算说出口。位置、力道、反应照实写，露骨也照写；写到身上就说部位，不用"那里""那个地方"代替。
他这句里有身体或动作在动时，我这一轮必须带（）写自己这一下的反应，不能只回一句台词；短回复也一样。"""

_PAREN_GROUP = """【括号】
（）里只写动作：偏头、按住手这类小动作也算，不算说出口。
他这句里有动作时，我这一轮必须带（）写自己这一下的反应，不能只回一句台词；短回复也一样。"""

# 群里：不写期待那一行（账是按人的，一句群话挂不到谁头上）
# 不想接就整条 [SKIP]——`commit` 认这个标记，一个消息都不发（`#438`）。
_FORMAT_GROUP = """【发出去的样子】
打出去的字写在最前面，一行一条消息。不想接就整条只写 [SKIP]。
说到头了（该散了、再聊就尬了）最后单独一行写 [收]，它不会被发出去。
有些话是他私下跟我说的，有些是我私下跟他说的。哪些能拿到群里、哪些只留给我俩，
我自己看这话本身——愿意让人知道的就说，不愿意的就不提。
除此之外不要写别的字。"""

# 合思（12-15）：期待那一栏走 felt 的 predict，不让她在正文里写「这句话的期待：」。
_FORMAT_MERGED = """【发出去的样子】
打出去的字写在最前面，一行是一条消息，一条里可以写两三句——别把一句话拆成三条。
写不清、或者露骨的地方要说明白，就多写几句，长一点没关系。
除此之外不要写别的字。"""


def style(group: bool = False, opening: bool = False) -> str:
    """风格规则（12-15 合思直接用这一份）。群聊去掉「小穴」那一行；主动开口加【怎么起】。"""
    if group:
        rules = "\n".join(x for x in _RULES.split("\n") if "小穴" not in x)
        parts = (rules, _PAREN_GROUP, _OPENING if opening else "", _FORMAT_GROUP)
    else:
        parts = (_RULES, _PAREN, _OPENING if opening else "", _FORMAT_MERGED)
    return "\n\n".join(b for b in parts if b)


# ---------------------------------------------------------------- 解析

# 「这句话的期待：…」。两种写法都收：带【】的、带冒号的。
# **不收「期待下次吧」这种正文**——所以"没冒号也没括号"的一律不算元数据。
RE_EXPECT_LINE = re.compile(
    r"^[ \t]*(?:【[ \t]*(?:这句话的)?期待[ \t]*】[ \t]*[：:]?[ \t]*(.*)"
    r"|(?:这句话的)?期待[ \t]*[：:][ \t]*(.*))[ \t]*\n?", re.M)
RE_STAGE_LINE = re.compile(r"^[①②③④⑤⑥⑦⑧⑨].*$\n?", re.M)

# 期待写成了我自己的感受（"我觉得他烦我"是我，"他大概会笑"是猜他）
_FEELING_HEAD = re.compile(r"^\s*我[^\n]{0,12}(觉得|感觉|心里|有点|好想|不想|怕)")
_RE_QUESTION = re.compile(r"(会不会|是不是|能不能|要不要)")

# 末条统计（12-06，验收用；`#537` 第 1 条）。只记账，不拦。
# 判据写死在这：以后改提示词拿同一把尺子量，别事后挑指标。
#   问句 = 问号/吗/呢收尾，或把话推回去（你自己说、你倒是…）
#   盖章 = 末条含收口词（把事钉死的那一类）
#   长条 = 去掉括号后超过 30 字的一条
RE_TAIL_ASK = re.compile(r"[?？]\s*$|(?:吗|呢)\s*$|你自己说|你倒是|你说怎么办|你说呢|你打算")
STAMP_WORDS = ("那就这样", "就这么定", "说定了", "就这么办", "反正就", "就这样吧",
               "我记着", "你看着办", "随你", "那就这么", "不说了")
RE_PAREN = re.compile(r"[（(][^）)]*[）)]")


def stats(says: list) -> dict:
    """按「一行 = 一条消息」数末条和长条（`say` 是整段，行才是发出去的条）。"""
    lines = [l.strip() for s in says for l in (s or "").split("\n") if l.strip()]
    if not lines:
        return {}
    tail = RE_PAREN.sub("", lines[-1]).strip()
    out = {"lines": len(lines)}
    if not tail:
        out["tail_paren"] = True        # 末条只剩动作：也是收口的一种，单记
    if RE_TAIL_ASK.search(tail):
        out["tail_ask"] = True
    if any(w in tail for w in STAMP_WORDS):
        out["tail_stamp"] = True
    longs = [l for l in lines if len(RE_PAREN.sub("", l).strip()) > 30]
    if longs:
        out["long_line"] = len(longs)
    return out


def _ngrams(s: str, n: int = ECHO_N) -> set:
    s = re.sub(r"\s+", "", s or "")
    return {s[i:i + n] for i in range(0, max(0, len(s) - n + 1))}


def _copied(part: str, src: str) -> bool:
    if not part or not src:
        return False
    return bool(_ngrams(part) & _ngrams(src))


_REPEAT_STRIP = re.compile(
    r"[\s。，,、.!！?？；;：:…~～\-—（）()【】\[\]「」『』\"'“”‘’]+")


def _said_norm(text) -> str:
    return _REPEAT_STRIP.sub("", str(text or ""))


def drop_repeat_first(says, previous: str, min_chars: int = 6) -> tuple:
    """新轮第一行和上一轮她 last 一句只差标点空白时，丢掉首行。

    只认规范化后完全相等且至少 min_chars 字（"嗯"这类不算）。
    返回 (新的 says, 是否丢了)。
    """
    lines = []
    for s in says or []:
        lines.extend([ln.strip() for ln in str(s or "").split("\n") if ln.strip()])
    if not lines:
        return list(says or []), False
    prev_lines = [ln.strip() for ln in str(previous or "").split("\n") if ln.strip()]
    prev = prev_lines[-1] if prev_lines else ""
    a, b = _said_norm(lines[0]), _said_norm(prev)
    if len(a) < int(min_chars) or a != b:
        return list(says or []), False
    kept = lines[1:]
    return (["\n".join(kept)] if kept else []), True


def parse(text: str, name: str = "", fen: str = "", group: bool = False) -> dict:
    """切开一次输出。永不抛异常。

    `name` / `fen` 传进来的话，顺手判有没有照抄（`echo_name` / `echo_fen`）——
    这两个只在日志里记比例，不拦：发出去也是她的话。
    """
    raw = markup.normalize_breaks(text or "").strip()
    flags = {}

    hits = list(RE_EXPECT_LINE.finditer(raw))
    expect = ""
    if hits:
        # 所有"期待行"都从正文里剪掉（多写的那几行也是元数据），值只取最后一行
        keep, pos = [], 0
        for m in hits:
            keep.append(raw[pos:m.start()])
            pos = m.end()
        keep.append(raw[pos:])
        raw = "".join(keep).strip()
        last = hits[-1]
        expect = (last.group(1) or last.group(2) or "").strip().split("\n")[0].strip()[:EXPECT_CAP]
        if len(hits) > 1:
            flags["multi_expect"] = len(hits)
    if not expect and not group:
        flags["no_expect"] = True      # 群里本来就不写这一行（`#438`）
    else:
        if _FEELING_HEAD.match(expect):
            flags["expect_feeling"] = True         # 写成了我的感受
        elif _RE_QUESTION.search(expect):
            flags["expect_question"] = True        # 写成问句，不是预测

    say = markup.scrub(raw)
    say = RE_STAGE_LINE.sub("", say).strip(" \n")
    if not say:
        flags["empty_say"] = True
        says = []
    else:
        says = [say[:SAY_CAP] if SAY_CAP > 0 else say]

    joined = "".join(says)
    if _copied(joined, name):
        flags["echo_name"] = True
    if _copied(joined, fen):
        flags["echo_fen"] = True

    return {"say": says, "expect": expect, "flags": flags, "stats": stats(says)}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "spec"
    if cmd == "spec":
        print(spec("又羞又气，还有点想笑", "只说一半，留个尾巴"))
    elif cmd == "parse":
        print(json.dumps(parse(sys.stdin.read()), ensure_ascii=False, indent=2))
    else:
        sys.exit(__doc__)
