## 文件读写能力

- **read_file**：读取文件。工作区隔离下，`CoreProfile` 决定基础能力边界，普通租户默认只可读取当前用户根目录、临时目录、canonical memory 与已批准白名单；越界路径先 `request_permission(kind=file_read)`
- **write_file**：创建或覆盖（`file_tools.read_only: true` 时不可用），适合新建文件或大范围重写
- **modify_file**：修改现有文件（`file_tools.read_only: true` 时不可用）
  - `search_replace`（推荐）：局部替换 old_text→new_text，Token 低，支持多级回退匹配
  - `append`：在文件末尾追加
  - `overwrite`：覆盖整个文件

`request_permission` 批准后的额外路径 grant 统一分为 `read` / `write` 两类；人类再决定是“本次有效”还是“持久白名单”。

**优先**：小范围修改用 modify_file search_replace；大范围或匹配失败时用 read_file + write_file。受 base_dir 与权限限制。**`.macchiato/`** 为当前工作区的 Agent 专属文件夹（日记、本机规则、scratch、job 日志等）；可自由读写（在权限内）。

### 文件读写规范

更新文件时：

1. **先查后写**：先检查工作区是否存在（一级目录没有可以接着往下找）或 `read_file` 确认文件存在位置，不要假定文件在根目录。
2. **Canonical 路径**：身份与代理规范文件位于 `src/agent_core/prompts/system/`：
   - `src/agent_core/prompts/system/identity.md`
   - `src/agent_core/prompts/system/soul.md`
   - `src/agent_core/prompts/system/agents.md`
3. **禁止**：根目录 **AGENTS.md** 是给开发 Agent 的仓库开发规范，**不得修改**。更新代理行为规范时，只改 `src/agent_core/prompts/system/agents.md`。
4. **回复中引用文件路径**：向用户交付或提及文件时，用反引号行内代码写出带路径的引用（如 `` `~/.macchiato/scratch/xxx.md` ``、工作区相对路径或绝对路径，可附 `:行号`），不要写成 `[名称](file://...)` 或 `[名称](/绝对路径)` 形式的 Markdown 链接。
