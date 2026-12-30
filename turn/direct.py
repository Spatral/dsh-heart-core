"""直连模型的 caller。

两处用它：

    think —— 生产。think 不需要历史（处境每轮现拼），每条都该是全新的一次。
             走网关的话会话会一轮轮续下去，她上一轮的 `<想>` 会被自己读回来（P3）；
             而且网关一次调用固定多吃 5–16 秒（12-01 实测）。直连 2.4 秒。
             人格不靠会话种子，靠 `system` 参数显式带（`persona.md`）。
    lab   —— 跑通链路、看格式够不够。

    python3 direct.py "他这句话"     # 跑一轮，打印每一步
"""
import json
import os
import sys
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import turn  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "dynamics"))
_V2 = os.path.dirname(HERE)
if _V2 not in sys.path:
    sys.path.insert(0, _V2)
import params  # noqa: E402  可调参数（v2/params.json，缺省=下面这些）
import settings as v2settings  # noqa: E402

KEY_FILE = os.getenv("V2_KEY_FILE", os.path.expanduser("~/.dsh/.env"))
CRED_FILE = os.getenv("V2_CRED_FILE", os.path.expanduser("~/.dsh/.credentials.yaml"))
SECRET_FILE = os.getenv("V2_SECRET_FILE", os.path.join(os.path.dirname(HERE), "state", "secret.json"))
# 面板 / API key 入口写进 state/secret.json 的键名（不写设置文件、不进日志）
_SECRET_KEYS = {"OPENCODE_GO_API_KEY": "opencode_api_key",
                "DEEPSEEK_API_KEY": "deepseek_api_key"}
# 模型名：先看 params.json 的 model.name，再看 V2_MODEL，最后才是这个常量。
MODEL = params.text("model.name", os.getenv("V2_MODEL", "deepseek-v4.1-flash"))
# 走哪条线（12-05 改）：opencode-go 和她说话用的是同一条、同一个模型；
# 以前默认是官方 deepseek-chat（非推理模型），于是"想"和"说"是两个脑子（`#482`）。
PROVIDER = os.getenv("V2_PROVIDER", v2settings.provider()).strip().lower()
TEMP = params.num("model.temp", float(os.getenv("V2_TEMP", "0.7")))
# 推理档：low 是她 headless 档里的值（cordis.patch.yml）。这个模型只认 low/high，
# medium 在 thinkingLevelMap 里是 null——填了等于没填。
REASONING = os.getenv("V2_REASONING", v2settings.reasoning()).strip().lower()
PERSONA = v2settings.persona_path()
ROUTES = {
    "opencode": {"url": "https://opencode.ai/inference/go/v1/chat/completions",
                 "key": "OPENCODE_GO_API_KEY"},
    "deepseek": {"url": "https://api.deepseek.com/chat/completions",
                 "key": "DEEPSEEK_API_KEY"},
}


def _max_tokens(kind: str) -> int:
    """max_tokens 必须是整数：params.json 的数读出来是 float，
    新中转（amr-link）会因此整单 400 invalid_request_error（12-25 实测 1200.0）。"""
    v = {"think": params.num("model.max_tokens_think", 2000),
         "note": params.num("model.max_tokens_note", 400)}.get(
             kind, params.num("model.max_tokens", 1200))
    return max(1, int(round(float(v))))


def _chat_url(base: str) -> str:
    """面板里填的可能是 base（.../v1）也可能已经是完整的 .../chat/completions。"""
    b = str(base or "").strip().rstrip("/")
    if not b:
        return ""
    if b.endswith("/chat/completions"):
        return b
    return b + "/chat/completions"


def _route() -> dict:
    """当前 provider 的地址与 key 名；面板写的 api_bases 覆盖默认地址。"""
    route = ROUTES.get(PROVIDER) or ROUTES["opencode"]
    base = _chat_url(v2settings.api_base(PROVIDER))
    return {"url": base or route["url"], "key": route["key"]}


SECRET_KEYS = {"opencode": "opencode_api_key", "deepseek": "deepseek_api_key"}


def route_info() -> dict:
    """当前主模型线路（给 AstrBot 的秘书判断器用）：不返回密钥值，只给 secret 键名。
    秘书不再接智谱；它和她说的是同一条线路、同一个模型。改模型/换线路后重启 v2 才变，
    和本模块 `MODEL` / `PROVIDER` 的生效时机一致。"""
    route = _route()
    return {"provider": PROVIDER, "model": MODEL, "url": route["url"],
            "secret_key": SECRET_KEYS.get(PROVIDER, "opencode_api_key")}


def _key(name: str) -> str:
    """先从环境拿，再查凭据库（600），最后退到 .env。key 只在内存里。"""
    v = os.getenv(name, "").strip()
    if v:
        return v
    sk = _SECRET_KEYS.get(name)
    if sk:
        try:
            with open(SECRET_FILE, encoding="utf-8") as fh:
                sv = str((json.load(fh) or {}).get(sk) or "").strip()
            if sv:
                return sv
        except (OSError, ValueError):
            pass
    try:
        import yaml  # 只是读一份 yaml；没有 pyyaml 就走下面的 .env
        refs = (yaml.safe_load(open(CRED_FILE, encoding="utf-8")) or {}).get("refs") or {}
        if str(refs.get(name) or "").strip():
            return str(refs[name]).strip()
    except Exception:  # noqa: BLE001
        pass
    for line in open(KEY_FILE, encoding="utf-8"):
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip()
    raise SystemExit(f"找不到 {name}")


def chat(kind: str, messages: list, system: str = "", tools: list | None = None,
         tool_choice=None, timeout: float | None = None) -> dict:
    """一次调用，返回整个 message（带 tool_calls）——回忆循环用它，`caller` 只用正文。

    思考开关跟 `caller` 一致：think 开 thinking（她用内部通道），note/appraise 关
    （潜意识是自动评估，不花推理；说才开）。
    带 tools 时不重试空返回：tool_calls 那一轮正文本来就是空的。
    """
    route = _route()
    msgs = []
    if str(system or "").strip():
        msgs.append({"role": "system", "content": str(system).strip()})
    msgs.extend(messages)
    payload = {
        "model": MODEL,
        "temperature": TEMP,
        "max_tokens": _max_tokens(kind),
        "messages": msgs,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"
    headers = {"Authorization": f"Bearer {_key(route['key'])}",
               "Content-Type": "application/json",
               "User-Agent": "heart-core/1.0"}
    if PROVIDER == "opencode":
        headers["x-opencode-session"] = uuid.uuid4().hex
        if kind in ("note", "appraise"):
            payload["thinking"] = {"type": "disabled"}
        elif REASONING:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = REASONING
    # 一轮模型调用的上限（12-15）：插件等 120 秒，_post 原来等 180——
    # 挂一次就会让插件先超时，然后就发「用户我说话坏了」。这里压到 60 秒。
    data = _post(route["url"], payload, headers,
                 timeout=timeout or float(os.getenv("V2_CHAT_TIMEOUT", "60")))
    ch = (data.get("choices") or [{}])[0]
    return {"message": ch.get("message") or {}, "finish": ch.get("finish_reason"),
            "usage": data.get("usage") or {}}


def caller(kind: str, prompt: str, system: str = "") -> str:
    """system —— 人格。think 每轮都带（会话不累积，人格就得每次给）。
    不给就还是"只有这一轮"，lab 里跑格式够用。
    """
    route = _route()
    msgs = []
    if str(system or "").strip():
        msgs.append({"role": "system", "content": str(system).strip()})
    msgs.append({"role": "user", "content": prompt})
    payload = {
        "model": MODEL,
        "temperature": TEMP,
        # 推理 token 也算在 max_tokens 里（12-05 实测 900 会被思考吃光、正文空）
        "max_tokens": _max_tokens(kind),
        "messages": msgs,
    }
    headers = {"Authorization": f"Bearer {_key(route['key'])}",
               "Content-Type": "application/json",
               # 不带 UA 会被 CF 挡成 403（12-05 实测，opencode-go 那条线）
               "User-Agent": "heart-core/1.0"}
    if PROVIDER == "opencode":
        # opencode-go 要这个头，不给就 400 MissingSessionID（`#479`）
        headers["x-opencode-session"] = uuid.uuid4().hex
        if kind == "note":
            # 只有 note 关思考。**gen 必须开着**（12-05 18:48 实测）：
            # 关掉以后模型没有内部通道，破甲段那些"先想清楚/没有命令和参数"的元指令
            # 直接写进正文发给她了（"那段里没有能实现的目标…下面是给他的回话：不去"）。
            # note 是压缩、输出不进消息，关掉安全。
            payload["thinking"] = {"type": "disabled"}
        elif REASONING:
            # deepseek 系的开思考是这个形状；这个模型只认 low/high（`#482`）
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = REASONING
    call_timeout = float(os.getenv("V2_CHAT_TIMEOUT", "60"))
    data = _post(route["url"], payload, headers, timeout=call_timeout)
    text = (data["choices"][0]["message"]["content"] or "").strip()
    # 思考 token 也算 max_tokens：脑子转太久时正文会是空的（12-05 实测 29.6s 空手而归）。
    # 空一次就关掉思考再要一遍——宁可这一次少想，也不要回一句"我think坏了"。
    if not text and (payload.get("thinking") or {}).get("type") == "enabled":
        # 这里以前只 pop reasoning_effort、thinking 还开着，等于原样再要一遍——
        # 12-07 17:56 就是这么连空两次，最后只能发"用户我说话坏了"。
        # think 的重试关掉思考（它是格式活，不靠内部通道）；gen 不关：
        # 12-05 18:48 实测关掉思考后，破甲段的元指令会跑进正文。
        payload.pop("reasoning_effort", None)
        if kind == "think":
            payload["thinking"] = {"type": "disabled"}
        data = _post(route["url"], payload, headers, timeout=call_timeout)
        text = (data["choices"][0]["message"]["content"] or "").strip()
        if not text:
            # 两次都空：把 finish_reason 记下来，下次查不用猜
            ch = (data.get("choices") or [{}])[0]
            sys.stderr.write(json.dumps({
                "level": "warn", "msg": "empty_completion", "kind": kind,
                "finish": ch.get("finish_reason"),
                "usage": data.get("usage"),
            }, ensure_ascii=False) + "\n")
    return text


def _post(url: str, payload: dict, headers: dict, timeout: float = 180) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


# 沙盒：想真跑又不碰她的档案，三个变量都要指到临时目录——
# 只改 MEM_DB 不够，心情和好感是各自独立的文件（12-01 吃过一次）。
#   MEM_DB=/tmp/x.db V2_MOOD_STATE=/tmp/mood.json V2_PEOPLE_DIR=/tmp/people python3 direct.py "…"

if __name__ == "__main__":
    text = sys.argv[1] if len(sys.argv) > 1 else "在干嘛"
    cid = sys.argv[2] if len(sys.argv) > 2 else "用户:FriendMessage:YOUR_OWNER_QQ"
    who = sys.argv[3] if len(sys.argv) > 3 else "YOUR_OWNER_QQ"
    persona = open(PERSONA, encoding="utf-8").read()

    def c(kind: str, prompt: str, system: str = "") -> str:
        return caller(kind, prompt, system or persona)   # 和生产同一个形状（`#482`）

    r = turn.run(cid, who, text, caller=c, dry=True, value=-0.2)
    print("他这句：", text)
    print("名 →", r["name"])
    print("分寸 →", r["fen"])
    print("说 →", r["say"])
    print("期 →", r["expect"])
    print("充电 →", r["charges"].get("mood"), "| 心情：", r["charges"].get("mood_line"))
    print("耗时 →", r["ms"])
    print("flags →", json.dumps(r["flags"], ensure_ascii=False))
