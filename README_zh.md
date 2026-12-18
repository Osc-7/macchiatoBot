# macchiatoBot

<p align="center">
  <strong>可扩展的个人 AI Agent（Personal Agent）—— 随身在线，并能灵活切换到你的任意一台机器上真正帮你干活。</strong>
</p>

<p align="center">
  <a href="https://github.com/Osc-7/macchiatoBot/actions/workflows/ci.yml"><img src="https://github.com/Osc-7/macchiatoBot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/macchiato-bot/"><img src="https://img.shields.io/pypi/v/macchiato-bot?label=macchiato-bot" alt="PyPI macchiato-bot"></a>
  <a href="https://pypi.org/project/macchiato-remote/"><img src="https://img.shields.io/pypi/v/macchiato-remote?label=macchiato-remote" alt="PyPI macchiato-remote"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg" alt="Python 3.11+">
</p>

<p align="center">
  中文 | <a href="README.md">English</a>
</p>

---

大多数 AI 助手被困在聊天框或一次性云端沙箱里，离你真正干活的文件、环境和算力隔着一堵墙。**macchiatoBot** 是一个**常驻运行、高度可扩展的个人 Agent（Personal Agent）**，让同一个 AI 助手真正接入你的工作流与日常生活：

- **一个跨端随身的个人 Agent** —— 在手机飞书、Web 界面（DSH）或终端 CLI 随时找它，或者由它按计划主动联系你；所有入口共享同一份身份、长期记忆与多 Thread 上下文。
- **灵活切换执行工作区** —— 按需在每个对话中自由切换「代码与工具实际在哪台机器执行」（云端主机、你的 MacBook、实验室工作站或 GPU 服务器），记忆、对话与模型 Key 全程无缝跟随。
- **即插即用的可扩展生态** —— 无需魔改内核，通过 Markdown Skills、本地/远程 MCP、外部 Coding/网络 Agent（Zed ACP & A2A）、多协议模型热重载和定时自动化持续扩展能力。

```text
  你在哪里找它                     常驻在线的个人 Agent                       真正执行任务的工作区
 ┌───────────────────┐            ┌──────────────────────────────┐          ┌──────────────────────────────┐
 │ 手机飞书 / Lark    │            │      macchiato-daemon        │          │ 云端 / 宿主机工作区           │
 │ DSH Web 界面      │─── IPC ───▶│  长期记忆 · LIVE_STATE · Goal │── 路由 ─▶│   常驻在线、独立隔离目录      │
 │ 终端 CLI          │            │  多 Thread · 定时任务 · 审批   │          ├──────────────────────────────┤
 │ MCP / 定时唤醒     │            │  多模型目录 · 并发子 Agent     │─── WS ──▶│ 你的笔记本 (macchiato-remote)│
 └───────────────────┘            └──────────────────────────────┘    │     │   操作本机文件、终端与本地 MCP │
                                                                      │     ├──────────────────────────────┤
                                                                      └───▶ │ GPU / 实验室服务器            │
                                                                            │   跑长任务、完成自动唤醒汇报   │
                                                                            └──────────────────────────────┘
```

---

## 核心亮点

### 1. 灵活选择执行工作区 —— 让 Agent 到你真正干活的地方去

不用把工程打包塞进受限沙箱。在任意一条对话里，你可以随时用 `/remote-use`、`/cloud-use` 或直接让 Agent 调用 `switch_workspace` 切换当前工作区：

- **云端 / 宿主机工作区（默认）**：7×24 小时在线，承载日常事务、定时简报与持久化文件；Linux 下支持每用户独立 OS 用户隔离（`runuser`）。
- **个人笔记本 / 工作站**：本机只装一个轻量 worker（`macchiato-remote`），只暴露你授权的目录 —— 在手机上发一句消息，就能让它帮你改本机代码、整理桌面文档、生成图表，甚至调用你本机的 **Remote MCP**（如本机 Chrome DevTools）。
- **GPU 服务器 / 算力节点**：直接在目标机器上启动编译、实验或训练脚本；超时的长耗时命令自动转入后台，跑完后 daemon 自动唤醒对话并推送结果，无需盯屏。
- **零重复配置**：记忆、对话、LLM Key 和渠道配置全部留在 daemon 端；被控机器只需安装 `macchiato-remote`（仅 4 个轻量依赖），按授权档位运行（`strict` / `dev` / `host-user` / `host-admin`），聊天附件自动通过二进制流镜像到目标目录的 `.macchiato/inbox/`。

### 2. 全面可扩展的 Personal Agent 架构

像搭积木一样不断给你的个人 Agent 增加新能力：

| 扩展层 | 扩展方式 |
|---|---|
| **Skills 技能系统** | 在 `~/.agents/skills/` 或 `<workspace>/.macchiato/skills/` 放入 `SKILL.md`，系统提示仅注入索引，按需通过 `load_skill` 渐进加载。 |
| **本地 & 远程 MCP** | 支持 `stdio` / `streamable_http` / `sse`；既可挂在云端 daemon，也可声明 `location: remote` 在切入远程工作区时自动挂上本机 MCP。 |
| **多 Agent 编排（原生 · ACP · A2A）** | 支持并发原生子 Agent 与 P2P 消息协作，并可出站调用本地 **Zed ACP** Coding Agent（如 Claude Code）和远端 **Linux Foundation A2A** Agent。 |
| **热重载多协议模型目录** | 支持 OpenAI 兼容、Anthropic Messages、Gemini 原生与 Codex OAuth；运行时通过 `/model add`、`/model reload` 动态增删切换，无需重启。 |
| **定时自动化、Goal 与唤醒** | YAML 声明式 cron 任务、跨轮次 Goal 多步目标自检、以及延迟/定时唤醒（`schedule_wake`）。 |
| **多渠道前端** | 终端 CLI、飞书/Lark（流式 Markdown 卡片 + 审批按钮）、DSH Web 界面（工作区文件/Office 预览、子 Agent 面板）、MCP stdio 服务。 |

### 3. 持续演化的记忆与多端 Thread 同步

- **一个 Principal，多条并行 Thread**：在飞书、CLI、Web 之间无缝同步同一套身份与对话；临时开一个话题 Thread 讨论专项问题，静置后自动提炼结论卡片回写到主对话，不弄乱主线。
- **四层记忆 + 跨 Thread `LIVE_STATE`**：工作窗口自适应压缩、基于 SQLite 追加事件日志（`threads.db`）的崩溃安全持久化、长期 `MEMORY.md`、可检索内容库（corpus），以及跨 Thread 共享的实时状态板 `LIVE_STATE`。

### 4. 安全边界随时可控

在任何对话中随时切换 Agent 的自主权限档位：

- `/ask` *（默认）* —— 越界路径读写或危险命令暂停执行，等你通过 CLI、飞书卡片或 Web 弹窗明确批准。
- `/auto` —— 由内核调用审查模型做安全审查后决定是否放行；审查模型由 `permissions.auto_review_provider` 指定（为空时回退 `llm.active`，审查调用会关闭思考，建议用快速非思考模型）。
- `/yolo` —— 免确认全自主执行（仅限管理员 Principal）。

---

## 3 分钟快速上手

### 方式一：源码运行（推荐，基于 `uv`）

环境要求：**Python 3.11+** 与 **[uv](https://docs.astral.sh/uv/)**。

```bash
git clone https://github.com/Osc-7/macchiatoBot.git
cd macchiatoBot
uv sync --all-extras

# 1. 交互式初始化：自动生成精简 config/config.yaml 与 .env (chmod 600)
uv run macchiato init

# 2. 一键体检：检查配置、API Key、扩展依赖与环境
uv run macchiato doctor

# 3. 启动你的个人 Agent daemon（终端 1）
uv run macchiato-daemon

# 4. 开始对话（终端 2）
uv run macchiato
# 或直接执行单条指令：
uv run macchiato "总结一下最近一周的 git 提交"
```

### 方式二：PyPI 全局安装

```bash
# 核心个人 Agent（CLI + daemon + remote worker + MCP server）
uv tool install macchiato-bot

# 按需安装可选功能扩展：
# uv tool install 'macchiato-bot[feishu]'   # 飞书 / Lark 长连接网关
# uv tool install 'macchiato-bot[oauth]'    # Codex OAuth (litellm)
# uv tool install 'macchiato-bot[docs]'     # 文档解析 (markitdown)
# uv tool install 'macchiato-bot[all]'      # 全部扩展

# 在 ~/.config/macchiato/ 生成用户级全局配置，并在固定数据目录下启动
# （init 会依次询问 provider 预设：默认 deepseek，另有 openai / anthropic / gemini / qwen / glm / opencode / custom，
#   以及 API key、时区、是否启用飞书）
mkdir -p ~/macchiato && cd ~/macchiato
macchiato init --global
macchiato doctor
macchiato-daemon
```

> 运行时状态（`data/`、`logs/` 与 IPC socket）默认存放在启动 `macchiato-daemon` 的当前目录下。建议在同一目录运行 `macchiato`，或设置环境变量 `SCHEDULE_AUTOMATION_SOCKET=/path/to/data/automation/automation.sock`。
>
> 需要退出登录后继续常驻时，可包一层 systemd **用户级**服务（`WorkingDirectory=%h/macchiato`、`ExecStart=%h/.local/bin/macchiato-daemon`、`Restart=on-failure`、`WantedBy=default.target`），再执行 `systemctl --user daemon-reload && systemctl --user enable --now macchiato-automation && loginctl enable-linger "$USER"`；源码 checkout 可直接用仓库的 `deploy/systemd/install.sh`。

### 方式三：Docker Compose 一键启动

需要 **Docker Compose >= 2.24**。

```bash
uv run macchiato init   # 或 cp config/config.example.yaml config/config.yaml && cp .env.example .env
mkdir -p data logs

docker compose up -d
docker compose exec daemon macchiato doctor
docker compose exec -it daemon macchiato

# 可选：同时启动飞书长连接网关
docker compose --profile feishu up -d --build
```

### 可选前端

- **飞书 / Lark 网关**：`uv tool install 'macchiato-bot[feishu]'`，`macchiato init --enable-feishu`（或手动加 `feishu:` 配置段），然后与 daemon 一起启动 `macchiato-feishu`。应用权限、事件订阅与排障见 [docs/feishu_zh.md](docs/feishu_zh.md)。
- **DSH Web UI**：把 macchiatoBot 作为 DeepSeek Harness 的 Agent 后端，需要额外安装 DSH 宿主 + [integrations/dsh-harness](integrations/dsh-harness/README.md) 插件；部署说明与已知坑见 [docs/dsh-harness-bridge.md](docs/dsh-harness-bridge.md)。

---

## 60 秒接入你的笔记本或 GPU 服务器（远程工作区）

让常驻云端的个人 Agent 安全操作任意一台机器上的指定目录：

```bash
# 1. 在 daemon 所在主机生成一次性 worker token（服务端仅保存 SHA-256 摘要）
uv run macchiato-remote gen-token --login macbook

# 2. 在你的笔记本 / GPU 机器安装超轻量 worker 并登录启动
uv tool install macchiato-remote
macchiato-remote login --server http://你的服务器地址:9380 --login macbook --token '<粘贴 token>'
macchiato-remote start --background
```

之后在 **CLI、飞书或 Web 界面** 随时切换当前对话的执行工作区：

```text
/remote-use macbook ~/Projects/my-app
/remote-status
/cloud-use
```

支持一键 SSH 隧道（`--ssh-tunnel`）、`<workspace>/.macchiato/mcp.yaml` 远程 MCP 以及二进制流附件同步，详见 [docs/remote-workspace_zh.md](docs/remote-workspace_zh.md)。

---

## 极简配置

配置采用严格 Pydantic 校验（`extra="forbid"`），除 `llm` 外的所有模块均内置开箱即用的生产默认值。一份可运行的 `config/config.yaml` 仅需约 20 行：

```yaml
llm:
  active: deepseek_flash        # 可选 gpt_5.6_sol / claude_sonnet / gemini_37_flash 等
  providers_dir: llm/providers.d
  stream: true
  max_tokens: 16384

time:
  timezone: Asia/Shanghai

command_tools:
  enabled: true
  workspace_isolation_enabled: true
  workspace_admin_memory_owners:
    - cli:root
```

- **配置发现顺序**：`$MACCHIATO_CONFIG` → `./config/config.yaml` → `<repo>/config/config.yaml` → `~/.config/macchiato/config.yaml`。
- **密钥管理**：API Key 统一放在 `.env` 中，配置里通过 `${ENV_VAR}` 引用。
- **配置模板**：精简起步见 [config/config.example.yaml](config/config.example.yaml)，完整全字段参考见 [config/config.full.example.yaml](config/config.full.example.yaml)。

---

## 包与常用命令

| 包名 | 定位 | 安装后的命令 |
|---|---|---|
| `macchiato-bot` | 完整 Personal Agent 运行时与可选渠道网关 | `macchiato`、`macchiato-daemon`、`macchiato-remote`、`macchiato-feishu`、`macchiato-mcp` |
| `macchiato-remote` | 轻量远程工作区 worker（仅 4 个依赖） | `macchiato-remote` |

**初始化与运维命令：**

```bash
macchiato init [--global]      # 交互式生成最小配置与 .env
macchiato doctor [--json]      # 一键检查配置、密钥、扩展依赖与 daemon 连通性
macchiato --version            # 查看当前安装版本
macchiato shell                # 进入 Kernel 系统诊断控制台
macchiato principal ...        # 离线 Principal / Thread 身份与合并管理
```

**常用斜杠命令（CLI 与飞书共用）：**

| 分类 | 命令 |
|---|---|
| **工作区切换** | `/remote-use <login> [path] [--profile dev]`、`/remote-status`、`/remote-release`、`/cloud-use` |
| **模型管理** | `/model`、`/model list`、`/model <name>`、`/model add <name> --base-url ... --model ... [--switch]`、`/model reload` |
| **Thread / 会话** | `/thread`、`/thread new [标题]`、`/thread use <id>`、`/session list`、`/session switch <id>`、`/new`、`/interrupt` |
| **审批模式** | `/ask`、`/auto`、`/yolo`、`/dangerously status` |
| **MCP 与帮助** | `/mcp list`、`/mcp attach <name>`、`/mcp detach <name>`、`/mcp reload`、`/help` |

---

## 架构与文档导航

底层采用清晰的三层解耦：**`AgentCore` 负责思考推理**、**`AgentKernel` 负责工具安全执行与工作区路由**、**`macchiato-daemon` 负责身份、多 Thread 持久态与自动化调度**。

| 主题 | 文档 |
|---|---|
| 架构设计与分层边界 | [docs/architecture_zh.md](docs/architecture_zh.md) · [English](docs/architecture.md) |
| 远程工作区与 Remote MCP | [docs/remote-workspace_zh.md](docs/remote-workspace_zh.md) · [English](docs/remote-workspace.md) |
| 飞书 / Lark 长连接接入 | [docs/feishu_zh.md](docs/feishu_zh.md) · [English](docs/feishu.md) |
| DSH Web UI 桥接部署 | [docs/dsh-harness-bridge_zh.md](docs/dsh-harness-bridge_zh.md) · [English](docs/dsh-harness-bridge.md) · [插件说明](integrations/dsh-harness/README.md) |
| Thread 与 AgentEndpoint 设计 | [docs/thread_endpoint_zh.md](docs/thread_endpoint_zh.md) |
| 生产部署（Docker Compose & systemd） | [deploy/README.md](deploy/README.md) |
| 可选社区 / 校园集成（Canvas / 水源 / 课表） | [docs/community-integrations.md](docs/community-integrations.md) |
| 参与贡献、安全策略与发版流程 | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [deploy/RELEASING.md](deploy/RELEASING.md) |

## 本地开发

```bash
uv sync --all-groups --all-extras
uv run pytest tests/test_config.py tests/test_setup_cli.py tests/test_cli.py -v --tb=short
uv run black --check src/ tests/
uv run isort --check-only src/ tests/
```

贡献流程与开发规范见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [AGENTS.md](AGENTS.md)。

## License

[MIT](LICENSE)
