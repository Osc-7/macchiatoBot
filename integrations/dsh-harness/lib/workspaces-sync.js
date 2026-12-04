/**
 * 扁平多 Thread 会话归一化：收敛掉 DSH 侧栏历史遗留的多工作区文件夹与孤儿空白草稿。
 *
 * 设计原因：
 *   1. macchiatoBot 在 DSH 中采用「扁平多 Thread 对话优先，工作区在 Thread 内通过 `/workspace` 或对话切换」。
 *   2. DSH 前端 `ui-conversation` 有硬约束：
 *      - 若 `workspaceRegistry` 完全为空，新会话输入框会进入 `inert` 禁用态；
 *      - 若某个历史「空白草稿会话」（从未发过消息）的 `cwd` 属于已删除的旧工作区，
 *        点进去同样会触发 `inert` 并提示「选择一个工作区开始」。
 *   3. 因此在宿主启动时：
 *      - 确保仅保留 1 个中立默认内部工作区（`homedir()`），让 `+ 新会话` 与输入框始终开箱即用；
 *      - 自动移除旧版同步留下的 `macbook · home`、`sii · lyx`、`macchiatoBot` 等文件夹分组；
 *      - 自动归档这些已删除工作区留下的「0 对话空白草稿」（如旧版自动生成的 `home`、`macchiatoBot` 空白行），
 *        所有已有对话记录的历史会话均完整保留、不受影响。
 */
import { homedir } from "node:os";
import { labConfig } from "./lab/config.js";
import { isDaemonArchiveSuppressed } from "./lab/sync-bus.js";
import { archiveDshSessionThread } from "./lab/wire.js";

export const name = "lab-workspaces-flat";
export const inject = ["workspaceRegistry", "sessionPersistence"];

export function apply(ctx) {
	/* 联动归档：侧栏点「归档会话」时，同步归档 daemon 侧对应的 Thread（内部同步隐藏时跳过回写）。 */
	const registry = ctx.workspaceRegistry;
	if (typeof registry?.archiveSession === "function") {
		const origArchive = registry.archiveSession.bind(registry);
		const wrappedArchive = async (sessionId, ...rest) => {
			const res = await origArchive(sessionId, ...rest);
			if (!isDaemonArchiveSuppressed(sessionId)) {
				void archiveDshSessionThread({ dshSessionId: sessionId, config: labConfig() }).catch(() => {});
			}
			return res;
		};
		ctx.effect(() => {
			registry.archiveSession = wrappedArchive;
			return () => {
				registry.archiveSession = origArchive;
			};
		}, "lab-workspaces-flat: 联动归档 daemon Thread");
	}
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

			/* 归档不属于默认工作区的孤儿空白草稿会话（无任何 turn/start 事件），避免点进后卡在「选择一个工作区开始」。 */
			const archived = new Set(ctx.workspaceRegistry.archivedSessionIds || []);
			const snapshots = await ctx.sessionPersistence.list();
			for (const snap of snapshots) {
				const header = snap?.header;
				if (!header?.id || archived.has(header.id)) continue;
				if (header.cwd === keep.path) continue;
				let handle;
				try {
					handle = await ctx.sessionPersistence.open(header.id, "read");
					const slice = await handle.read(0, 64);
					const events = Array.isArray(slice) ? slice : slice?.events;
					if (Array.isArray(events) && !events.some((ev) => ev?.type === "turn/start")) {
						await ctx.workspaceRegistry.archiveSession(header.id);
						archived.add(header.id);
					}
				} catch {
					/* ignore unreadable session */
				} finally {
					await handle?.close?.().catch?.(() => {});
				}
			}
		} catch (error) {
			ctx.logger?.warn?.(`lab-workspaces-flat: 归一化工作区失败：${String(error?.message || error)}`);
		}
	};

	ctx.effect(() => {
		void normalize();
	}, "lab-workspaces-flat: 收敛为单一内部默认工作区并清理孤儿空白草稿");
}
