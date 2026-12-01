/**
 * 把「机器 → proj」同步成 DSH 的工作区条目，让左侧栏直接体现工作区拆分。
 *
 * 远端机器的 proj 落在 `~/mnt/<机器>/<proj>`：有 lab-mount@ 的 FUSE 挂载就是挂载点，
 * 没有就建一个空目录当占位——工具执行由 daemon 路由到 worker，不依赖这个目录的内容。
 * 选中这个工作区的会话由 turn.js 按路径解析成机器/proj，再切 daemon 的远程工作区。
 * 本机（login 为空）直接用 proj 的真实路径，目录不存在就跳过。
 *
 * 同步是幂等的：`workspaceRegistry.create()` 对已存在的目录只返回已有条目，不改标题。
 * 定时跑（60s）是因为 `/proj add` 新增的 proj 不用重启就能出现在侧栏。
 */
import { existsSync, mkdirSync } from "node:fs";
import { listMachines, workspacePathOf } from "./lab/workspace-model.js";

export const name = "lab-workspaces-sync";
export const inject = ["workspaceRegistry"];

/** 准备好这条机器/proj 的工作区目录；本机路径不存在时返回 false。 */
function prepare(machine, proj) {
	const path = workspacePathOf(machine, proj);
	if (!path) return false;
	if (!machine.login) return existsSync(path);
	mkdirSync(path, { recursive: true });
	return true;
}

export function apply(ctx) {
	let running = false;

	const sync = async () => {
		if (running) return;
		running = true;
		try {
			const { machines } = listMachines();
			for (const machine of machines) {
				for (const proj of machine.projs) {
					const path = workspacePathOf(machine, proj);
					try {
						if (!prepare(machine, proj)) continue;
						await ctx.workspaceRegistry.create(path, `${machine.name} · ${proj.name}`);
					} catch (error) {
						ctx.logger?.debug?.(`lab-workspaces-sync: 跳过 ${path}：${String(error?.message || error)}`);
					}
				}
			}
		} finally {
			running = false;
		}
	};

	ctx.effect(() => {
		void sync();
		const timer = setInterval(() => {
			void sync();
		}, 60_000);
		return () => clearInterval(timer);
	}, "lab-workspaces-sync: 定时同步机器/proj 工作区");
}
