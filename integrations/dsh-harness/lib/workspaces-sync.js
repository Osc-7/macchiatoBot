/**
 * 扁平多 Thread 会话归一化：收敛掉 DSH 侧栏历史遗留的多工作区文件夹。
 *
 * 设计原因：
 *   1. macchiatoBot 在 DSH 中采用「扁平多 Thread 对话优先，工作区在 Thread 内通过 `/workspace` 或对话切换」。
 *   2. 但 DSH 前端 `ui-conversation` 有硬约束：若 `workspaceRegistry` 完全为空（0 个工作区），
 *      新会话输入框会进入 `inert` 禁用态并强制提示「请先选择工作区」。
 *   3. 因此在宿主启动时：
 *      - 确保仅保留 1 个中立默认内部工作区（`homedir()`），让 `+ 新会话` 与输入框始终开箱即用；
 *      - 自动移除旧版同步留下的 `macbook · home`、`sii · lyx`、`macchiatoBot` 等文件夹分组
 *        （`workspaceRegistry.delete()` 只删分组，不删任何历史会话）。
 */
import { homedir } from "node:os";

export const name = "lab-workspaces-flat";
export const inject = ["workspaceRegistry"];

export function apply(ctx) {
	const normalize = async () => {
		try {
			const fallbackPath = homedir();
			const keep = await ctx.workspaceRegistry.create(fallbackPath, "默认");
			for (const ws of ctx.workspaceRegistry.list()) {
				if (ws.id === keep.id) continue;
				try {
					await ctx.workspaceRegistry.delete(ws.id);
				} catch (error) {
					ctx.logger?.debug?.(
						`lab-workspaces-flat: 移除旧工作区分组 ${ws.title} 失败：${String(error?.message || error)}`,
					);
				}
			}
		} catch (error) {
			ctx.logger?.warn?.(`lab-workspaces-flat: 归一化工作区失败：${String(error?.message || error)}`);
		}
	};

	ctx.effect(() => {
		void normalize();
	}, "lab-workspaces-flat: 收敛为单一内部默认工作区");
}
