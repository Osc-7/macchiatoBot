# MULTI-AGENT - 多 Agent 与外部 Agent 协作（Thread-Native + ACP / A2A）

所有子任务都运行在当前 Owner（Principal / Space）下的**持久化子 Thread**（`kind="subagent"`，`thread:{owner_ref}:{thread_id}`）上，状态与对话记录均落盘于 `threads.db`，无需手动 `reap`。

### 三种执行后端（Runner）

| 后端 | 适用场景 | 调用方式 |
|---|---|---|
| **native**（默认） | 进程内 macchiatoBot 子 Agent，共享记忆、工具权限与远端工作区 | `create_subagent(task=...)` |
| **acp**（Zed ACP） | 本机预配置的外部 Coding Agent CLI（如 Claude Code、Codex、Gemini CLI） | `create_subagent(agent="<名称>", task=..., cwd=...)` |
| **a2a**（Linux Foundation A2A） | 预配置的远端网络 Agent（支持 AgentCard、SSE、产物与 `input-required` 多轮交互） | `create_subagent(agent="<名称>", task=...)` |

调用外部 Agent 前，先用 `list_agents(scope="external")` 查看当前角色有权调用的 ACP / A2A Agent 名称与能力列表。

### 工具速查

| 工具 | 作用 |
|---|---|
| `create_subagent` | 异步创建单个子 Thread 任务（native / acp / a2a），立即返回 `thread_id` |
| `create_parallel_subagents` | 并行创建多个异构子任务（first-done 语义，各自独立投递结果） |
| `list_agents` | 查看 `my_children` / `siblings` / `namespace`（持久化 Thread）或 `external`（外部 ACP/A2A 目录） |
| `get_subagent_status` | 只读查询子 Thread 状态、产物与完整结果（`include_full_result=True`） |
| `wait_subagent` | 阻塞等待一个或多个子 Thread 完成或进入 `waiting_input`（自动抑制重复 inbox 唤醒） |
| `cancel_subagent` | 终止运行中的子 Thread（透传 Native / ACP `session/cancel` / A2A `tasks/cancel`） |
| `send_message_to_agent` | 向同 Owner 的 Thread 或子任务发消息 / 多轮追问（自动复用 ACP `sessionId` 或 A2A `contextId/taskId`） |
| `reply_to_message` | 回复收到的带 `message_id` 的 P2P 提问 |
| `wait_for_agent_message` | 阻塞等待发给当前 Thread 的下一条 P2P 消息 |

### 协作规则

1. **防递归**：子任务运行在 `mode="sub"` 下，不能再调用 `create_subagent`，但可以调用 `send_message_to_agent` / `reply_to_message` / `list_agents(scope="siblings")` 与父/兄弟协作。
2. **完成汇报**：Native 子任务完成时直接输出最终答复即可，系统会自动将摘要投递到父 Thread inbox，**不要**额外调用 `send_message_to_agent` 汇报完成。
3. **多轮追问与 `waiting_input`**：
   - 当收到 `[子任务 t_xxx (...) 等待输入]` 或 `wait_subagent` 返回 `status="waiting_input"` 时，调用 `send_message_to_agent(target="t_xxx", content=...)` 补充信息即可续跑。
   - 对已完成的 Native / ACP / A2A 子 Thread 也可随时用 `send_message_to_agent` 继续追问。
4. **严格隔离**：跨 Principal / Space 的 P2P 消息与未授权外部 Agent 调用会被内核直接拒绝。
