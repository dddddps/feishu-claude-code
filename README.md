# 飞书 × Claude Code Agent

把 **Claude Code** 接入**飞书（Lark）**：在飞书里和机器人对话，就能让它在你的机器上对话、调用工具与 skill、读写文件、执行命令——还能看图。基于飞书**长连接（WebSocket）**，**无需公网域名 / 反向代理 / HTTPS 证书**。

> ⚠️ **安全提醒**：机器人以 `bypassPermissions` 运行，意味着**任何能在飞书与它对话的人，都能驱动这台机器执行命令、读写文件**。请务必把飞书应用的可用范围限制在可信的人，或自行加白名单（见[安全](#安全)）。

---

## 特性

- 🔌 **长连接接入**：用飞书官方 SDK 的 WebSocket 长连接收事件，无需公网地址。
- 🧠 **完整 Agent 能力**：后端是 `claude-agent-sdk` 驱动的真正的 Claude Code，可用 `Bash / Read / Write / Edit / Glob / Grep`、MCP、以及 `~/.claude/` 下的 skill。
- 🗂️ **多会话隔离**：每个单聊 / 群聊各自独立上下文，自动续接（基于 Claude Code session）。
- 🖼️ **图片输入**：发图片或图文混排，agent 会用 Read 工具看图后回应。
- ⌨️ **指令支持**：内置 `/help`、`/model`、`/clear`，并可透传 `/init`、`/review`、`/simplify` 等 Claude Code 命令。
- 🔁 **健壮性**：消息去重、收到即 ACK（耗时处理放子线程，避免飞书超时重发）、同会话串行。
- 🔐 **认证解耦**：不内置任何 API Key，直接复用本机 `claude` CLI 的认证（订阅登录 / API Key / Vertex AI / Bedrock 均可）。

---

## 工作原理与架构

```
   飞书用户                                            这台机器（你的服务器/电脑）
  ┌─────────┐    长连接 WebSocket(出站)   ┌────────────────────────────────────────────┐
  │  发消息  │ ─────────────────────────► │  bot.py                                      │
  │ /发图片  │   im.message.receive_v1    │   ├─ lark-oapi ws.Client  收事件/回 ACK       │
  └─────────┘                            │   ├─ 去重 + 子线程处理                          │
       ▲                                 │   ├─ 解析文本/图片(下载到 media/)               │
       │   reply (im/v1/messages/reply)  │   └─ claude-agent-sdk ──► claude CLI          │
       └─────────────────────────────────┤                              │  (Claude Code) │
                                         │                              ▼                │
                                         │                     工具/skill/读写/执行命令     │
                                         └──────────────────────────────┬───────────────┘
                                                                        ▼
                                                          Claude 模型（订阅/API/Vertex/Bedrock）
```

### 为什么用长连接而不是 Webhook
飞书事件订阅有两种：把事件 POST 到你的「请求地址（Webhook）」，或让 SDK 主动建立**长连接**接收。后者由本机**出站**连飞书，因此**不需要公网 IP、不需要域名、不需要 HTTPS 证书**，部署在内网或个人电脑上也能跑。本项目用长连接。

### 一条消息的处理流程
1. **收事件**：`lark.ws.Client` 通过长连接收到 `im.message.receive_v1`。
2. **去重 + ACK**：用 `message_id` 去重；处理逻辑丢进**子线程**，`on_message` 立即返回，让 SDK 第一时间回 ACK——否则 Claude 响应较慢时飞书会超时**重发**。
3. **解析消息**：文本直接取用；图片 / 富文本(post) 通过 `im/v1/messages/{id}/resources` 下载到本地 `media/`，把绝对路径写进给 agent 的提示，让其用 `Read` 工具看图。
4. **调用 Agent**：`claude-agent-sdk` 以 `bypassPermissions` 运行 Claude Code；按 `chat_id` 用 `resume=session_id` 续接上下文，同一会话加锁串行，不同会话并行。
5. **回复**：取 agent 最终的文本，经 `im/v1/messages/{id}/reply` 回到飞书。

### 认证如何工作
`bot.py` **不直接处理 Claude 的认证**。它拉起本机的 `claude` CLI，沿用你给 Claude Code 配好的认证方式。无论是 `claude login`（订阅）、`ANTHROPIC_API_KEY`、Vertex AI 还是 Bedrock，机器人都会照用。需要额外环境变量时，写进 `config.json` 的 `env` 字段或 systemd 的 `Environment=`。

---

## 前置条件

1. **Python 3.10+**
2. **Claude Code CLI** 已安装并完成认证：
   ```bash
   curl -fsSL https://claude.ai/install.sh | bash
   claude login          # 或配置 API Key / Vertex / Bedrock
   ```
   验证：`claude --version` 能输出版本，且 `claude -p "hi"` 能正常返回。
3. **一个飞书自建应用**（见下一节）。

---

## 飞书应用配置

到 [飞书开放平台](https://open.feishu.cn/) → 开发者后台：

1. **创建企业自建应用**，记下 **App ID** 和 **App Secret**。
2. **添加「机器人」能力**：应用功能 → 机器人 → 启用。
3. **事件订阅**：
   - 订阅方式选 **「使用长连接接收事件」**（不要填请求地址）。
   - 添加事件：**接收消息 `im.message.receive_v1`**（确保是 **v2.0** 格式）。
4. **权限管理**，开通以下权限（缺一不可）：

   | 权限 scope | 作用 |
   |---|---|
   | `im:message` | 消息基础权限 |
   | `im:message:send_as_bot` | 以机器人身份发消息（回复）|
   | `im:message.p2p_msg:readonly` | **读取用户发给机器人的单聊消息**（⚠️ 见下方避坑）|
   | `im:message.group_at_msg:readonly` | 读取群里 @机器人 的消息（需要群聊时加）|
   | `im:resource`（如有）| 下载消息中的图片/文件（用图片功能时建议加）|

   > ⚠️ **最容易踩的坑**：只开 `im:message` 是**收不到单聊消息**的——长连接会建好、心跳正常，但事件一条都不推。必须额外开 **`im:message.p2p_msg:readonly`**。详见[常见问题](#常见问题)。

5. **发布版本**：版本管理 → 创建版本 → 申请发布。**权限 / 事件 / 可用范围的任何改动都必须发新版本并通过审核才生效。**
6. **可用范围**：把要使用的人（至少你自己）加入应用可用范围。
7. 发布后，在飞书里把机器人**加为联系人**（单聊）或**拉进群** @它。

---

## 安装

```bash
git clone https://github.com/<your-name>/feishu-claude-code.git
cd feishu-claude-code

# 一键安装（创建 venv + 装依赖 + 生成 config.json）
bash scripts/install.sh
```

或手动：

```bash
python3 -m venv venv          # Debian/Ubuntu 若报错：sudo apt-get install -y python3-venv
venv/bin/pip install -r requirements.txt
cp config.example.json config.json
```

---

## 配置

编辑 `config.json`：

```jsonc
{
  "app_id": "cli_xxxxxxxxxxxx",          // 飞书 App ID
  "app_secret": "your-feishu-app-secret",// 飞书 App Secret

  "cwd": "",                             // agent 工作目录，留空=当前用户 home
  "default_model": "opus",               // opus | sonnet | haiku
  "system": "……",                        // 追加到 Claude Code 预设之上的系统提示

  // 可选：为 Claude Code 注入认证环境变量。用 claude login / API Key 的可整段删除。
  "env": {
    "CLAUDE_CODE_USE_VERTEX": "1",
    "ANTHROPIC_VERTEX_PROJECT_ID": "your-gcp-project",
    "CLOUD_ML_REGION": "global"
  }
}
```

凭证也可改用环境变量 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`（优先级高于 config.json）。

**认证三选一示例**
- 订阅登录：装好 CLI 后执行 `claude login`，`config.json` 里**删掉 `env`**即可。
- Anthropic API Key：`env` 里设 `"ANTHROPIC_API_KEY": "sk-ant-..."`。
- Vertex AI：如上例（机器需具备 GCP ADC，如 GCE 默认服务账号或 `gcloud auth application-default login`）。

---

## 运行

### 前台（调试用）
```bash
./run.sh
# 看到「启动飞书机器人（Agent SDK / 长连接）…」且无报错即成功
```

### 后台常驻（systemd，推荐）
```bash
# 1) 按模板替换 <USER> 和路径
cp feishu-claude-bot.service.example feishu-claude-bot.service
#   编辑 feishu-claude-bot.service，把 <USER> 改成你的用户名

# 2) 安装并启动
sudo cp feishu-claude-bot.service /etc/systemd/system/feishu-claude-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now feishu-claude-bot

# 3) 运维
journalctl -u feishu-claude-bot -f          # 实时日志
sudo systemctl restart feishu-claude-bot    # 改完代码/配置后重启
```

> systemd 里 **`HOME` 和 `PATH` 必须正确**：`HOME` 指向你的家目录（才能读到 `~/.claude` 配置），`PATH` 要包含 `claude` CLI 所在目录（通常 `~/.local/bin`）。模板里已给出。

---

## 使用

| 在飞书发送 | 效果 |
|---|---|
| 任意文字 | 与 Claude Code agent 对话，可让它执行任务 |
| 发图片 / 图文 | 下载后让 agent 看图回应 |
| `/help` | 显示帮助 |
| `/model` | 查看当前模型 |
| `/model sonnet` | 切换模型（按聊天记忆，上下文保留）|
| `/clear` | 清空当前会话上下文 |
| `/init` `/review` `/simplify` `/run` … | 透传给 Claude Code 执行的命令 |

- **单聊**：所有消息都会回应。
- **群聊**：只在 **@机器人** 时回应。

---

## 安全

- 机器人以 **`bypassPermissions`** 运行，工具调用**不弹确认、直接执行**。
- **任何能给机器人发消息的人 = 拥有这台机器的操作能力。** 请：
  - 把飞书应用「可用范围」限制到可信成员；
  - 或在 `_process()` 里按 `data.event.sender.sender_id.open_id` 加**白名单**，只放行特定用户；
  - 在隔离的机器 / 受限账户下运行。
- 切勿把 `config.json`（含 App Secret）提交到仓库——已在 `.gitignore` 中忽略。

---

## 常见问题

**长连接已连上、心跳正常，但发消息机器人毫无反应？**
最常见原因是**权限不全**。`im:message` 不覆盖单聊接收，必须加 **`im:message.p2p_msg:readonly`**（群聊则加 `im:message.group_at_msg:readonly`），并**重新发布版本**。可把日志调成 DEBUG（`bot.py` 里 `log_level=lark.LogLevel.DEBUG`）确认是否真有数据帧到达——只有 ping/pong 就说明事件没被投递，问题在飞书侧配置（权限 / 事件未加 / 未发版 / 可用范围）。

**同一条消息被回复了两次 / 飞书重发？**
说明 ACK 太慢。本项目已用「收到即 ACK + 子线程处理 + message_id 去重」规避；若仍出现，检查是否阻塞了 ws 事件循环。

**发图片报「下载资源失败 code=…」？**
给应用加 `im:resource` 权限并重新发版。

**`claude: command not found` / agent 不工作（systemd 下）？**
service 的 `PATH` 没包含 `claude` 所在目录，或 `HOME` 不对导致读不到 `~/.claude`。按模板设好 `Environment=PATH=` 和 `Environment=HOME=`。

**`/help` 不工作？**
飞书里的 `/help` 是本项目实现的；Claude Code 的**纯 TUI 内置命令**（如真正的 `/help`）在 SDK 环境下不可用，但 skill / 插件命令（`/review` `/init` `/simplify` 等）可透传执行。

**回复被截断？**
飞书单条文本有长度上限，超长会被截。可自行在 `_reply` 里做分段发送。

---

## 项目结构

```
feishu-claude-code/
├── bot.py                              # 主程序
├── requirements.txt
├── config.example.json                # 配置模板（复制为 config.json）
├── feishu-claude-bot.service.example   # systemd 模板
├── run.sh                              # 前台启动
├── scripts/install.sh                  # 一键安装
├── README.md
└── LICENSE
```

---

## 致谢

- 架构参考了社区项目 [qingpingwang/remote-claude-code](https://github.com/qingpingwang/remote-claude-code)。
- 基于 [lark-oapi](https://github.com/larksuite/oapi-sdk-python) 与 [claude-agent-sdk](https://github.com/anthropics/claude-agent-sdk-python)。

## License

[MIT](./LICENSE)
