# heart-core 0.1.0

一个独立的对话内核：情感、记忆、两通道决策和行为意图。它只接收事件、产出意图，不带 QQ、AstrBot 或群聊适配器。

## 要求

- Python 3.11+（使用标准库，不需要第三方依赖）
- SQLite 带 FTS5
- 这是直接运行的源码包，不需要 pip install；`pyproject.toml` 只提供项目元数据

## 启动

```bash
cp settings.example.json settings.json      # 填 owner_qq / owner_cid 和模型配置
export OPENCODE_GO_API_KEY=...              # 或按自己的 provider 配置 API key
./memory/run.sh                             # 记忆服务；空库会自动建表
./server/run.sh                             # 内核服务
python3 tools/probe.py                      # 健康检查，返回 0 即正常
```

设置文件里 `owner_qq`、`owner_cid` 按你的通道填写；不填时内核仍能启动，但记忆域归属为空。模型名、温度和长度在 `params.json` 里。

## 默认人格

默认人格在 `personas/default.md`。改它或在 `settings.json` 的 `persona_path` 里指定别的文件；环境变量 `V2_PERSONA` 优先级最高。

## 接口

Unix socket，一行一个 JSON。`heart.turn` 吃归一化事件，返回意图：

```json
{"op":"heart.turn","args":{
  "v":1,"id":"evt_1","type":"chat.message",
  "time":"2026-01-01T00:00:00+08:00","source":"channel:local",
  "session":{"id":"s_1","kind":"private"},
  "actor":{"id":"u_1","kind":"owner"},
  "payload":{"text":"在吗"},
  "reply_to":null
}}
```

返回 `{"ok":true,"result":{"intents":[...],"meta":{...}}}`。`intents` 里是 `intent.speak` / `intent.silence` / `intent.reach_out`。旧的 `op=turn` 仍可用，返回原来的 `messages` 形状。

## 范围

这个包只带内核和记忆。群聊、私聊、作息、日记、场景等外部适配器是可选的，不在这里；`chat-group` / `chat-private` 应由宿主通道实现。`heart/contracts.py` 是事件和意图的版本化契约。

## 许可证

MIT，见 `LICENSE`。

## 升级与排错

- 记忆库在 `memory/state/memories.db`，首次启动会按 `memory/schema.sql` 初始化。
- 运行状态在 `state/`，再分发时不要带上它。
- 日志：`memory/run.sh` / `server/run.sh` 的输出重定向到你自己的日志文件。
- 人格不生效时，先看 `settings.json` 的 `persona_path` 和 `V2_PERSONA`。
