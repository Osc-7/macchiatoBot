# Thread 与 AgentEndpoint

本文是 AgentCore 抽取 Thread、以及前端统一走 AgentEndpoint 的实现说明。代码以本文描述的边界为准。

## 1. 目标

一个人对应一个 Principal。CLI、飞书、DSH、Dashboard（`web`）和水源（`shuiyuan`）均通过渠道认证 + `LoginBinding` 进入，不再用 `source + user_id` 当作身份。水源用户各自建立独立的受限 `role="user"` Principal。

可恢复、可跨入口共享的对话状态是 Thread。Thread 由追加事件日志和派生 checkpoint 组成，存放于 owner 目录的 `threads.db`。`OwnerContext` 统一承载 `owner_ref`、`os_user`、`memory_dir` 和规范化命名空间，确保跨渠道共享同一份记忆、工作区与 ACL。AgentCore、CorePool、CoreEntry、CoreSession 和 AgentKernel 保持原名和执行职责。

AgentEndpoint 是前端进入 daemon 的统一入口，负责渠道/Principal 认证、选择 active Thread 和受理输入。ThreadCoordinator 保证同一个 Thread 同时只有一个 turn 可以提交。所有 IPC 接口（除 `ping`、`hello`、`thread_login`、`thread_bind_redeem` 外）均强制要求已完成认证。

## 2. 分层

```text
CLI / 飞书网关 / 水源连接器 / DSH 网关 / Dashboard / MCP / Cron
        |
        v
Automation IPC（严格认证：hello / thread_login / thread_* / run_turn_stream）
        |
        v
AgentEndpoint          认证、active Thread、OwnerContext、TurnProfile
        |
        v
ThreadCoordinator      每 Thread 一个队列，turn 状态，inbox 唤醒
        |
        v
KernelScheduler + CorePool（键为 thread:{owner_ref}:{thread_id}）
        |
        v
AgentCore.run_loop + TurnBuffer
        |
        v
AgentKernel            工具、权限、路径授权、远程路由、上下文压缩
        |
        v
ThreadStore            events / turns / checkpoint / journal / inbox
```

| 模块 | 路径 | 负责 |
|---|---|---|
| Thread 模型与存储 | `src/agent_core/thread/` | 事件日志、turn、checkpoint、journal、inbox、合并维护（`maintenance.py`） |
| 身份与 Owner 上下文 | `src/agent_core/kernel_interface/owner.py`、`src/system/automation/auth/` | `OwnerContext`、Principal、Space、LoginBinding、绑定码、channel token |
| 入口与调度 | `src/system/automation/endpoint.py`、`thread_coordinator.py` | 认证后的输入、单写者队列、输出路由信息 |
| 前端入口 | `src/frontend/feishu/`、`shuiyuan_integration/`、`dashboard/`、`mcp_server/`、`integrations/dsh-harness/` | 各自渠道凭本机 token 完成 `hello` + `thread_login` 后经 IPC 进入 AgentEndpoint |
| CLI 管理命令 | `src/macchiato_bot_cli/thread_admin.py` | `principal bootstrap/merge/cleanup` |

前端仍然只解析输入、展示输出和转发回调。身份由服务端决定，请求体里没有 `principal_id`。

## 3. 身份与存储

全局库默认在 `data/auth/principals.db`：

- `principals`：`principal_id`、显示名、角色、`os_user`、记忆目录、合并状态
- `spaces`：群聊数据边界，键是 `(channel_id, external_id)`
- `login_bindings`：`(channel_id, external_id) -> principal_id`
- `binding_codes`：一次性绑定码的哈希
- `channel_credentials`：飞书、DSH 网关 token 的哈希
- `active_threads`：Principal 或 Space 最近一次提交所在的 Thread
- `endpoint_overrides`：某个入口上手动切换后的 Thread
- `endpoint_presence`：最近活跃入口，供后台 turn 投递

每个 Principal 或 Space 一个 `threads.db`。`owner_ref` 是 `principal_id` 或 `space_id`。读取接口都校验 owner，不能跨身份检索。

事件是事实来源。checkpoint 是带 `upto_seq` 的派生缓存，可以从事件重建。用户输入在 accept 时写入 `turns.input_ref`，只有 `commit_turn` 成功后才进入 `events`。未提交的助手回复、工具结果和隐藏推理不会进入事件日志。

checkpoint 保存最近精确消息、摘要、压缩轮次、目标、已确认决定、未解决问题、artifact 引用、job 状态、模型选择和 token 用量。`core_profile` 不写入 Thread，由 owner 和 Thread kind 推导。`remote_workspace` 属于 Principal 与设备的绑定，不放进对话 checkpoint。

隐藏推理在本轮内存上下文中保留，提交前由 `strip_reasoning` 从 checkpoint 消息里去掉。恢复后的工具调用继续走现有的空 reasoning 合成路径。

## 4. Turn 与并发

状态：`pending -> running -> committed`。失败是 `failed`，崩溃或取消是 `interrupted`。

`commit_turn` 在 `BEGIN IMMEDIATE` 里做这些事：

1. 比较 `threads.head_seq` 和 turn 的 `base_seq`，不一致抛出 `ThreadConflict`。
2. 连续分配事件序号。
3. 写入 checkpoint，并令 `upto_seq` 等于新的 head。
4. 消费本轮用掉的 inbox。
5. 把 turn 标为 `committed`。

daemon 启动时，`pending` turn 重新排队。`running` turn 标为 `interrupted`，并补写 `user_input` 和 `turn_interrupted`。中断事件带上 journal 里已完成和状态未知的工具。不自动重跑正在执行的 turn。

副作用工具的幂等键是 `thread_id + turn_id + call_index + args_hash`。`tool_call_id` 由模型生成，不能当幂等键。同一个键已经 `finished` 时，Kernel 直接返回记录的结果。

同一个 Thread 由 ThreadCoordinator 的一个队列串行执行。不同 Thread 可以并发。后台 job、子任务和 P2P 消息只追加 inbox，不改 `head_seq`，因此不会让正在提交的 turn 发生 CAS 冲突。`wake=true` 且 Thread 空闲时，协调器再排一个 `system` turn。正在执行的用户 turn 不会被后台事件改写；结果在下一轮构建上下文时进入 working set。

进程内不使用带 TTL 的租约。DSH worker 在进程外执行时，`turns.lease_owner` 和 `turns.lease_expires_at` 记录租约。过期后该 turn 标为 `interrupted`。fencing token 仍然是 `(turn_id, base_seq)`。

## 5. AgentEndpoint

`AgentEndpoint` 是 daemon 内的无连接态对象。IPC 连接上缓存 `ChannelSession` 和 `AuthContext`。

认证分两级：

1. Channel。CLI 的 uid 来自 `SO_PEERCRED`，客户端不能自己声明 uid。飞书和 DSH 网关携带 channel token。
2. Principal。`(channel_id, external_id)` 必须已经在 `login_bindings` 里。没有绑定时返回登录指引，不创建 AgentCore，也不写 turn 或事件。

active Thread 的解析顺序：

1. 请求里显式给出的 `thread_id`，且必须属于当前 `owner_ref` 并处于 open
2. 该 endpoint 的 `endpoint_overrides`，且目标仍 open
3. Principal 或 Space 的最近 active chat，否则最近一条 open chat
4. 都没有时新建该入口的 home Thread

每次成功提交都更新 Principal 的 active 指针。`switch_thread` 和 `new_thread` 改当前 endpoint 的 override，不复制历史。`follow` 把当前入口显式切到 Principal 最近使用的 Thread。飞书本地 `session_overrides.json` 不参与路由。

TurnProfile 由 owner 和 Thread kind 决定 Core 权限，Channel 只叠加额外限制（例如未绑定的群成员禁止副作用工具、按角色/隔离策略决定 `allow_workspace_switch` 与只读工具边界）。因此 CLI 和飞书交替使用同一 Thread 时不重建工具注册表。

用户 turn 的结果和 `ask_user` 回到发起它的 endpoint。inbox 唤醒的 system turn 发往该 owner 最近活跃的 endpoint。

## 6. 登录与群聊

- `macchiato principal bootstrap` 创建管理员 Principal，并绑定本机 `host_id:uid`。迁移时会给旧的 `cli:root` 做同样的事。
- 已登录 CLI 执行 `/bind feishu` 生成 6 位绑定码，只存哈希，10 分钟内有效，只能使用一次。用户在飞书私聊发送 `/bind 123456` 完成绑定。
- 群聊映射为 Space。群 Thread 的 `owner_ref` 是 `space_id`，每条事件记录发言人。已绑定的发言人记 `principal_id`，未绑定的记 `ext:feishu:{open_id}`，可以说话，但不能调用副作用工具。
- 个人 Thread 的检索看不到群 Thread，反过来也一样。检索结果包含 `thread_id`、`event_seq`、时间和来源 channel。

`macchiato principal merge --from --into` 把源 Principal 的 Thread 行复制到目标库，并把它标成 `merged`。长期记忆文件按节追加，不做语义合并。

## 7. 运行时唯一轨道

所有对话与后台任务均运行在单轨 Principal/Space + Thread 模型之上（旧版 `ChatHistoryDB`、`checkpoint.json`、`SessionRegistry`、`CoreSessionAdapter`、`tools/factory.py` 与 `thread/importer.py` 均已退役）：

- 普通与后台 Endpoint turn 统一使用 `thread:{owner_ref}:{thread_id}` 作为 CorePool session key，`owner_ref` 由 Principal 或 Space 决定，`threads.db` 放在 owner 目录里。
- CorePool 启动恢复（`restore_from_checkpoints`）仅扫描 `threads.db` 中近期活跃的 open Thread，并用其中的 `ThreadCheckpoint` 恢复内存上下文。
- AgentCore 在 `TurnBuffer` 中暂存本轮事件，由 `ThreadCoordinator` 统一原子提交到 `threads.db`。
- `chat_search` / `chat_context` / `chat_scroll` 均由 `ThreadStore` 驱动；`thread_history` IPC 供 Dashboard 等前端按 owner 隔离读取对话历史。
- 跨渠道的记忆目录、workspace、tmp、overflow 和路径 ACL 统一由 `OwnerContext` 归一化到 `principal/<principal_id>` 或 `space/<space_id>`（水源独立 Principal 落在各自隔离目录）。
- 后台通知（Cron、bash job、subagent）通过 `ThreadCoordinator` 提交子线程并向父 Thread 追加 inbox 事件，不直接覆盖父 turn。

## 8. Thread-Native Subagent 与外部 Agent（Zed ACP / A2A）

Subagent 不再使用进程内 `sub:*` 临时会话或 `_zombies` 僵尸表，而是直接建立为同一 `owner_ref` 下的持久化子 Thread（`kind="subagent"`，`parent_thread_id` 指向父 Thread）：

- **统一编排**：`SubagentManager`（`src/system/multi_agent/manager.py`）管理子 Thread 的创建、元数据状态机（`threads.meta_json`）、结果持久化、父 Thread inbox 通知、`wait_subagent` 去重、多轮跟进（`send_message_to_agent`）与启动孤儿恢复（`recover_orphaned_runs`）。
- **三种可插拔 Runner**（`src/system/multi_agent/runners/`）：
  - `native`（`NativeRunner`）：在子 Thread `thread:{owner_ref}:{child_tid}` 上运行内置 `AgentCore`（`mode="sub"`），继承父级 `OwnerContext`、权限策略与远程 workspace。
  - `acp`（`ACPRunner`，Zed Agent Client Protocol）：通过本地子进程 stdio JSON-RPC 2.0 驱动外部编码 CLI（Claude Code、Codex、Gemini CLI、OpenCode 等），支持 warm 多轮复用、`fs/read_text_file` / `fs/write_text_file` 工作区沙箱、以及 `session/request_permission` 桥接到 macchiatoBot 审批流。
  - `a2a`（`A2ARunner`，Linux Foundation Agent2Agent Protocol）：通过 HTTP JSON-RPC + SSE 调用远端 A2A Agent（自动发现 `/.well-known/agent-card.json`、支持 `message/stream` 失败降级 `message/send` + `tasks/get` 轮询、`input-required` 多轮交互与 `tasks/cancel`）。
- **统一持久化与检索**：无论是 Native、ACP 还是 A2A，子任务的对话历史、工具轨迹、思考与产物都会通过 `ThreadStore` 落盘到子 Thread 的 `events` 表并进入 FTS 检索；完成后无需 `reap_subagent`（已退役），结果可随时通过 `get_subagent_status` / `chat_search` 查阅，空闲子 Thread 可直接用 `send_message_to_agent` 发起下一轮。
- **配置与权限**：外部 Agent 在 `config/config.yaml` 的 `multi_agent.acp_agents` / `multi_agent.a2a_agents` 中声明，按 `allowed_roles` 控制可见性与调用权限；跨 Principal 的 P2P 与子任务访问均被拒绝。ACP 子进程在未显式覆盖 `env.HOME` 时自动继承对应 Principal `os_user` 的家目录。

## 9. 跨 Thread 共享实时状态（LIVE_STATE）与多路去重 Recall

为消除同 Principal/Space 多 Thread 间的「4 小时 TTL 摘要真空期」同时保持 `system_prompt` 静态不破坏 KV 前缀缓存：

- **`LIVE_STATE`（`threads.db` 的 `live_state_items` / `live_state_meta`）**：由 `LiveStateWorker`（`src/system/automation/live_state_worker.py`）在对话停顿（默认 15 分钟防抖）、长聊阈值或跨 Thread / `cron` 启动前按需 flush 时增量提炼最新事实，已解决事项以 `status="resolved"` 保留一段 TTL 以压制尚未同步的旧 `MEMORY.md` 条目，并可选导出 `{memory_dir}/LIVE_STATE.md`。
- **缓存友好的尾插注入**：`system_prompt` 不再包含动态召回结果；`<shared-state>`（仅首轮一次）与 `<shared-state-update>`（仅当其他 Thread 发生变更时尾插 1~3 行 diff，跳过自产变更）以及 `<memory-recall>` 仅注入当前轮内存 `ConversationContext`，不写入 `events.user_input` 原始记录，上下文压缩时自动剥离。
- **三路去重 Recall**：触发 `RecallPolicy` 时联合检索 `MemoryCorpus`、同 Owner 跨 Thread `events_fts`（排除当前 Thread）以及当前活跃工作区（自动路由本机或远程 worker）下的 `.macchiato/journal/*.md`，并按 `dedup_key` 在本会话内去重。

## 10. 命令

```text
macchiato principal bootstrap --name NAME [--uid N] [--host-id ID]
macchiato principal merge --from PRINCIPAL --into PRINCIPAL [--auth-db PATH]
macchiato principal cleanup [--auth-db PATH] [--apply] [--drop-legacy KEY]
```

对话里：

```text
/login
/thread list|switch <id>|new [title]|follow|delete <id>
/bind feishu
```

未完成 hello、没有绑定、或伪造 open_id 的请求停在 AgentEndpoint，不会 acquire Core。
