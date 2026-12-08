/**
 * DSH 会话命令：Principal 登录 + 多 Thread 对话 + Thread 内工作区按需切换 + 用量查看。
 *
 *   /principal                       查看当前 Principal 身份、沙箱与已绑定渠道
 *   /principal bind [dsh|feishu]     签发 6 位一次性绑定码（10 分钟有效）
 *   /login <6位绑定码> [备注名]       兑换绑定码，把当前 DSH 登录切换到对应 Principal
 *   /logout                          清除显式绑定，恢复宿主机同 UID 默认 Principal
 *
 *   /thread                          列出当前 Principal 下的活跃 Thread（含各自绑定的工作区）
 *   /thread use <thread_id>          把当前 DSH 窗口切换到指定 Thread（支持跨端接力飞书/CLI）
 *   /thread new [标题]               为当前窗口新建一个干净 Thread（默认本机工作区）
 *   /thread title <新标题>           修改当前 Thread 标题
 *
 *   /workspace                       查看当前 Thread 的工作区状态与在线远程机器列表
 *   /workspace local                 释放当前 Thread 的远程绑定，切回 Principal 本机工作区
 *   /workspace <login>[:<path>]      在当前 Thread 内直接连接远程 worker 工作区（无需预置配置）
 *
 *   /machine · /proj                 保留三层目录快捷别名，切换后立即同步给当前 Thread
 *   /usage                           查看当前 Thread 的上下文占用与 token 花费
 */
import {
	clearDshPrincipalState,
	generateDshExternalId,
	labConfig,
	mbotIdentity,
	readDshPrincipalState,
	setPinnedThread,
	writeDshPrincipalState,
} from "./lab/config.js";
import { releaseChannel } from "./lab/remote-fs.js";
import { triggerThreadSync } from "./lab/sync-bus.js";
import { MbotLink, authenticateDsh, clearDshThreadCache, redeemDshBindCode } from "./lab/wire.js";
import {
	deleteBinding,
	describeSelection,
	getBinding,
	listMachines,
	normalizeDir,
	resolveSessionWorkspace,
	setBinding,
	upsertProj,
} from "./lab/workspace-model.js";
import { invalidateRemoteWorkspaceCache } from "./workspace-files.js";

export const name = "lab-mbot-commands";
export const inject = ["commands"];

function currentBinding(sessionId) {
	const binding = getBinding(sessionId);
	if (binding) return binding;
	const machines = listMachines();
	return { machine: machines.default_machine, proj: "", dir: "", legacyPath: "" };
}

function machineLine(machine, currentMachine, currentProj) {
	const mark = machine.name === currentMachine ? "●" : "○";
	const projs = machine.projs.map((proj) =>
		machine.name === currentMachine && proj.name === currentProj ? `[${proj.name}]` : proj.name,
	);
	return `${mark} ${machine.name}${machine.login ? "" : "（本机）"}  ${projs.length === 0 ? "（无 proj）" : projs.join(" ")}`;
}

/** 在当前 Thread 上即时应用远程或本机工作区切换。 */
async function syncDaemonWorkspaceForSession(dshSessionId, { login = "", path = "" }, displayTitle = "") {
	const config = labConfig();
	const identity = mbotIdentity(dshSessionId, config);
	const link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
	try {
		const auth = await authenticateDsh(link, {
			clientId: identity.clientId,
			config,
			dshSessionId,
			threadTitle: identity.threadTitle,
			displayTitle,
			ensureThread: true,
			timeoutMs: 15_000,
		});
		if (!login) {
			await link.request("remote_workspace_release", { client_id: identity.clientId }, { timeoutMs: 30_000 });
			releaseChannel(dshSessionId);
			invalidateRemoteWorkspaceCache(dshSessionId);
			triggerThreadSync({ titleOnly: true });
			return { threadId: auth.threadId, mode: "local", state: null };
		}
		const used = await link.request(
			"remote_workspace_use",
			{ client_id: identity.clientId, login, path: path || "~", profile: "dev" },
			{ timeoutMs: 120_000 },
		);
		if (used && used.ok === false) {
			throw new Error(`${login} 拒绝了工作区 ${path || "~"}`);
		}
		releaseChannel(dshSessionId);
		invalidateRemoteWorkspaceCache(dshSessionId);
		triggerThreadSync({ titleOnly: true });
		return { threadId: auth.threadId, mode: "remote", state: used?.state ?? null };
	} finally {
		link.close();
	}
}

export function apply(ctx) {
	/* ------------------------------------------------------- /principal */
	ctx.commands.register({
		name: "principal",
		description: "查看当前登录的 Principal 身份，或签发跨端绑定码（/principal bind [dsh|feishu]）",
		input: { hint: "留空查看身份 / bind [dsh|feishu] 签发 6 位绑定码", attachments: false },
		handler: async ({ agent, rawInput }) => {
			const raw = String(rawInput ?? "").trim();
			const parts = raw ? raw.split(/\s+/) : [];
			const config = labConfig();
			const sessionId = String(agent?.session?.id ?? "principal");
			const identity = mbotIdentity(sessionId, config);
			let link;
			try {
				link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
				const auth = await authenticateDsh(link, {
					clientId: identity.clientId,
					config,
					dshSessionId: sessionId,
					threadTitle: identity.threadTitle,
					ensureThread: false,
					timeoutMs: 10_000,
				});
				if (parts[0]?.toLowerCase() === "bind" || parts[0]?.toLowerCase() === "code") {
					const targetChannel = (parts[1] || "dsh").toLowerCase();
					const issued = await link.request(
						"thread_bind_issue",
						{ client_id: identity.clientId, channel_id: targetChannel },
						{ timeoutMs: 10_000 },
					);
					const code = issued?.code || "—";
					const tip =
						targetChannel === "feishu"
							? `请在飞书私聊发送：/bind ${code}`
							: `请在目标 DSH 对话框发送：/login ${code}`;
					return {
						kind: "success",
						text: `已为 Principal ${auth.ownerRef} 签发 ${targetChannel.toUpperCase()} 绑定码：${code}（10 分钟内一次性有效）\n${tip}`,
					};
				}
				const who = await link.request("thread_whoami", { client_id: identity.clientId }, { timeoutMs: 10_000 });
				const saved = readDshPrincipalState();
				const lines = [
					`Principal：${who.principal_id}（role=${who.role}, os_user=${who.os_user || "—"}）`,
					`登录方式：${saved ? `显式绑定 (${saved.externalId})` : `宿主机同 UID 默认绑定 (${who.thread_scope_id || "local"})`}`,
					`当前窗口 Thread：${identity.pinnedThreadId || auth.threadId || "（发送首条消息时自动创建）"}`,
				];
				const bindings = Array.isArray(who.bindings) ? who.bindings : [];
				if (bindings.length > 0) {
					lines.push("", "已绑定入口：");
					for (const b of bindings) {
						lines.push(`  • [${b.channel_id}] ${b.external_id}`);
					}
				}
				lines.push(
					"",
					"用法：/principal bind dsh（签发 DSH 登录码） / /principal bind feishu / /login <6位码> / /logout",
				);
				return { kind: "success", text: lines.join("\n") };
			} catch (error) {
				return { kind: "error", text: `查询 Principal 失败：${String(error?.message || error)}` };
			} finally {
				link?.close();
			}
		},
	});

	/* ----------------------------------------------------------- /login */
	ctx.commands.register({
		name: "login",
		description: "用 6 位一次性绑定码登录并切换到目标 Principal",
		input: { hint: "<6位绑定码> [可选设备备注]", attachments: false },
		handler: async ({ rawInput }) => {
			const parts = String(rawInput ?? "").trim().split(/\s+/).filter(Boolean);
			const code = parts[0] || "";
			const label = parts.slice(1).join("-");
			if (!/^\d{6}$/.test(code)) {
				return {
					kind: "error",
					text: "用法：/login <6位数字绑定码> [备注名]\n（可在 CLI 执行 `/bind dsh`、飞书发送 `/bind dsh` 或已登录 DSH 执行 `/principal bind dsh` 获取绑定码）",
				};
			}
			const config = labConfig();
			const externalId = generateDshExternalId(label || "web");
			let link;
			try {
				link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
				const redeemed = await redeemDshBindCode(link, {
					clientId: "dsh:login",
					config,
					code,
					externalId,
					timeoutMs: 10_000,
				});
				writeDshPrincipalState({
					externalId,
					principalId: String(redeemed?.principal_id || ""),
				});
				clearDshThreadCache();
				invalidateRemoteWorkspaceCache();
				triggerThreadSync();
				return {
					kind: "success",
					text:
						`登录成功！当前 DSH 已绑定到 Principal：${redeemed?.principal_id}\n` +
						`绑定标识：${externalId}\n` +
						`可输入 /principal 查看详情，或输入 /thread 查看该 Principal 下的对话列表。`,
				};
			} catch (error) {
				return { kind: "error", text: `绑定码登录失败：${String(error?.message || error)}` };
			} finally {
				link?.close();
			}
		},
	});

	/* ---------------------------------------------------------- /logout */
	ctx.commands.register({
		name: "logout",
		description: "退出显式绑定的 Principal，恢复宿主机默认身份",
		handler: () => {
			const had = readDshPrincipalState();
			clearDshPrincipalState();
			clearDshThreadCache();
			invalidateRemoteWorkspaceCache();
			triggerThreadSync();
			return {
				kind: "success",
				text: had
					? `已清除显式绑定 (${had.externalId})，恢复为宿主机默认 Principal。`
					: "当前未设置显式绑定，已处于宿主机默认 Principal。",
			};
		},
	});

	/* ---------------------------------------------------------- /thread */
	ctx.commands.register({
		name: "thread",
		description: "管理多 Thread 对话：列出、跨端切换已有 Thread、新建或改标题",
		input: { hint: "留空列出 / use <thread_id> / new [标题] / title <新标题>", attachments: false },
		handler: async ({ agent, rawInput }) => {
			const sessionId = String(agent.session.id ?? "");
			const displayTitle = String(agent.session.header?.title ?? "").trim();
			const raw = String(rawInput ?? "").trim();
			const parts = raw ? raw.split(/\s+/) : [];
			const sub = (parts[0] || "list").toLowerCase();
			const rest = raw.slice(parts[0]?.length || 0).trim();
			const config = labConfig();
			const identity = mbotIdentity(sessionId, config);
			let link;
			try {
				link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
				const auth = await authenticateDsh(link, {
					clientId: identity.clientId,
					config,
					dshSessionId: sessionId,
					threadTitle: identity.threadTitle,
					displayTitle,
					ensureThread: sub !== "list" && sub !== "ls",
					timeoutMs: 15_000,
				});

				if (sub === "list" || sub === "ls") {
					const listed = await link.request("thread_list", { client_id: identity.clientId, limit: 30 }, { timeoutMs: 10_000 });
					const threads = Array.isArray(listed?.threads) ? listed.threads : [];
					const currentTid = identity.pinnedThreadId || auth.threadId;
					if (threads.length === 0) {
						return { kind: "success", text: `Principal ${auth.ownerRef} 下暂无 Thread（直接发消息会自动创建）。` };
					}
					const lines = [`Principal ${auth.ownerRef} 的活跃 Thread（● = 当前窗口绑定）：`, ""];
					for (const item of threads) {
						const tid = String(item.thread_id || "");
						const mark = tid === currentTid ? "●" : "○";
						const title = String(item.title || "（无标题）");
						const rw = item.remote_workspace;
						const wsTag =
							rw && typeof rw === "object" && rw.login
								? `  [${rw.login}:${rw.resolved_path || rw.requested_path || "~"}]`
								: "  [本机]";
						const updated = String(item.updated_at || "").slice(5, 16).replace("T", " ");
						lines.push(`${mark} ${tid}  ${title}${wsTag}  (seq=${item.head_seq ?? 0}${updated ? `, ${updated}` : ""})`);
					}
					lines.push(
						"",
						"用法：左侧栏点「新建对话」即开独立新 Thread；也可在本窗口用 `/thread use <thread_id>` 接力已有 Thread，或 `/thread new [标题]`。",
					);
					return { kind: "success", text: lines.join("\n") };
				}

				if (sub === "use" || sub === "switch") {
					if (!rest) return { kind: "error", text: "用法：/thread use <thread_id>（可填前缀，先用 /thread 查看列表）" };
					const listed = await link.request("thread_list", { client_id: identity.clientId, limit: 100 }, { timeoutMs: 10_000 });
					const threads = Array.isArray(listed?.threads) ? listed.threads : [];
					const exact = threads.find((t) => String(t.thread_id) === rest);
					const prefixHits = exact ? [exact] : threads.filter((t) => String(t.thread_id).startsWith(rest));
					if (prefixHits.length === 0) {
						return { kind: "error", text: `未找到匹配的 Thread：${rest}` };
					}
					if (prefixHits.length > 1) {
						return {
							kind: "error",
							text: `前缀 ${rest} 匹配到多个 Thread：${prefixHits.map((t) => t.thread_id).join(", ")}`,
						};
					}
					const target = prefixHits[0];
					const targetTid = String(target.thread_id);
					await link.request("thread_switch", { client_id: identity.clientId, thread_id: targetTid }, { timeoutMs: 10_000 });
					setPinnedThread(sessionId, targetTid, {
						ownerRef: auth.ownerRef,
						lastSyncedSeq: Math.max(0, Number(target.head_seq ?? 0) || 0),
					});
					/* 切换 Thread 后清掉窗口级本地工作区覆盖，直接沿用目标 Thread 自己的工作区状态 */
					deleteBinding(sessionId);
					releaseChannel(sessionId);
					clearDshThreadCache();
					invalidateRemoteWorkspaceCache(sessionId);
					triggerThreadSync({ titleOnly: true });
					const rw = target.remote_workspace;
					const wsDesc =
						rw && typeof rw === "object" && rw.login
							? `${rw.login}:${rw.resolved_path || rw.requested_path || "~"}`
							: "Principal 本机工作区";
					return {
						kind: "success",
						text: `当前窗口已切换到 Thread：${targetTid}（${target.title || "无标题"}）\n工作区：${wsDesc}`,
					};
				}

				if (sub === "new") {
					const title = rest || displayTitle || identity.threadTitle;
					const created = await link.request(
						"thread_new",
						{ client_id: identity.clientId, title },
						{ timeoutMs: 10_000 },
					);
					const newTid = String(created?.thread_id || "").trim();
					if (!newTid) return { kind: "error", text: "创建新 Thread 失败" };
					setPinnedThread(sessionId, newTid, { ownerRef: auth.ownerRef, lastSyncedSeq: 0 });
					deleteBinding(sessionId);
					releaseChannel(sessionId);
					clearDshThreadCache();
					invalidateRemoteWorkspaceCache(sessionId);
					triggerThreadSync();
					return {
						kind: "success",
						text: `已新建并切换到 Thread：${newTid}（标题：${title}；默认使用本机工作区，可用 /workspace 按需切换远程机器）`,
					};
				}

				if (sub === "title" || sub === "rename") {
					if (!rest) return { kind: "error", text: "用法：/thread title <新标题>" };
					const renamed = await link.request(
						"thread_rename",
						{ client_id: identity.clientId, thread_id: auth.threadId, title: rest },
						{ timeoutMs: 10_000 },
					);
					triggerThreadSync({ titleOnly: true });
					return { kind: "success", text: `已更新 Thread ${renamed?.thread_id || auth.threadId} 标题为：${renamed?.title || rest}` };
				}

				return { kind: "error", text: "用法：/thread  |  /thread use <thread_id>  |  /thread new [标题]  |  /thread title <新标题>" };
			} catch (error) {
				return { kind: "error", text: `Thread 操作失败：${String(error?.message || error)}` };
			} finally {
				link?.close();
			}
		},
	});

	/* ------------------------------------------------------- /workspace */
	ctx.commands.register({
		name: "workspace",
		description: "查看或在当前 Thread 内切换本机 / 远程机器工作区（无需前置选工作区）",
		input: { hint: "留空查看状态与在线机器 / local 切回本机 / <login>[:<绝对路径>] 切远程", attachments: false },
		handler: async ({ agent, rawInput }) => {
			const sessionId = String(agent.session.id ?? "");
			const displayTitle = String(agent.session.header?.title ?? "").trim();
			const raw = String(rawInput ?? "").trim();
			const config = labConfig();
			const identity = mbotIdentity(sessionId, config);

			if (!raw) {
				let link;
				try {
					link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
					const auth = await authenticateDsh(link, {
						clientId: identity.clientId,
						config,
						dshSessionId: sessionId,
						threadTitle: identity.threadTitle,
						displayTitle,
						ensureThread: Boolean(identity.pinnedThreadId),
						timeoutMs: 10_000,
					});
					const statusParams = auth.kernelSessionId
						? { client_id: identity.clientId, session_id: auth.kernelSessionId }
						: { client_id: identity.clientId };
					const status = await link.request("remote_workspace_status", statusParams, { timeoutMs: 10_000 });
					const hasThread = Boolean(auth.threadId && auth.kernelSessionId);
					const st = hasThread ? status?.state : null;
					const remoteActive = Boolean(hasThread && status?.active && st?.login);
					const workers = Array.isArray(status?.connected_workers) ? status.connected_workers : [];
					const lines = [
						`当前 Thread：${auth.threadId || "（未创建，发消息自动创建）"}（Principal: ${auth.ownerRef}）`,
					];
					if (remoteActive) {
						const onlineText = status.worker_online ? "在线" : "离线";
						lines.push(
							`当前工作区：远程 ${st.login}:${st.resolved_path || st.requested_path || "~"}（${onlineText}）`,
						);
					} else {
						lines.push(`当前工作区：Principal 本机默认工作区（os_user=${auth.login?.os_user || "local"}）`);
					}
					if (workers.length > 0) {
						lines.push("", "当前在线的远程机器（macchiato-remote）：");
						for (const w of workers) {
							const mark = remoteActive && st?.login === w.login ? "●" : "○";
							const label = w.device_label ? ` (${w.device_label})` : "";
							const defWs = w.default_workspace ? `（默认目录 ${w.default_workspace}）` : "";
							lines.push(`  ${mark} ${w.login}${label}${defWs}`);
						}
					} else {
						lines.push("", "当前在线的远程机器：（暂无已连接的 macchiato-remote worker）");
					}
					lines.push(
						"",
						"Thread 内切换用法：",
						"  • /workspace <login>            切到该在线机器的默认工作区",
						"  • /workspace <login>:/abs/path  切到远程机器指定目录",
						"  • /workspace local              释放远程工作区，切回本机",
					);
					return { kind: "success", text: lines.join("\n") };
				} catch (error) {
					return { kind: "error", text: `查询工作区状态失败：${String(error?.message || error)}` };
				} finally {
					link?.close();
				}
			}

			const lower = raw.toLowerCase();
			if (lower === "local" || lower === "off" || lower === "release" || lower === "none") {
				try {
					deleteBinding(sessionId);
					const res = await syncDaemonWorkspaceForSession(sessionId, { login: "", path: "" }, displayTitle);
					return {
						kind: "success",
						text: `Thread ${res.threadId} 已释放远程绑定，切回 Principal 本机工作区。`,
					};
				} catch (error) {
					return { kind: "error", text: `切回本机工作区失败：${String(error?.message || error)}` };
				}
			}

			const colon = raw.indexOf(":");
			const login = (colon < 0 ? raw : raw.slice(0, colon)).trim();
			let targetPath = colon < 0 ? "" : raw.slice(colon + 1).trim();
			if (!login) {
				return { kind: "error", text: "用法：/workspace local  |  /workspace <login>[:<路径>]" };
			}
			try {
				if (!targetPath) {
					/* 未填路径时优先查该在线 worker 声明的 default_workspace */
					const link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
					try {
						await authenticateDsh(link, { clientId: `${identity.clientId}:ws-lookup`, config, timeoutMs: 8_000 });
						const status = await link.request("remote_workspace_status", { client_id: `${identity.clientId}:ws-lookup` });
						const hit = (status?.connected_workers || []).find((w) => w.login === login);
						targetPath = String(hit?.default_workspace || "~");
					} finally {
						link.close();
					}
				}
				deleteBinding(sessionId);
				const res = await syncDaemonWorkspaceForSession(sessionId, { login, path: targetPath }, displayTitle);
				const resolved = res.state?.resolved_path || res.state?.requested_path || targetPath;
				return {
					kind: "success",
					text: `Thread ${res.threadId} 已切换到远程工作区：${login}:${resolved}`,
				};
			} catch (error) {
				return { kind: "error", text: `切换远程工作区失败：${String(error?.message || error)}` };
			}
		},
	});

	/* ---------------------------------------------------------- /machine */
	ctx.commands.register({
		name: "machine",
		description: "按预设机器/proj 快捷切换当前 Thread 的工作机器（也可直接用 /workspace <login>:<path>）",
		input: { hint: "机器名，或 机器:/绝对路径；留空列出预设与在线机器", attachments: false },
		handler: async ({ agent, rawInput }) => {
			const sessionId = String(agent.session.id ?? "");
			const displayTitle = String(agent.session.header?.title ?? "").trim();
			const binding = currentBinding(sessionId);
			const machines = listMachines();
			const raw = String(rawInput ?? "").trim();

			if (raw.length === 0) {
				const lines = [`预设机器（默认：${machines.default_machine}）：`, ""];
				for (const machine of machines.machines) {
					lines.push(machineLine(machine, binding.machine, binding.proj));
				}
				lines.push("", "提示：无需写预设也可直接用 `/workspace <login>:/path` 或 `/workspace local` 在当前 Thread 内切换。");
				return { kind: "success", text: lines.join("\n") };
			}

			if (raw.toLowerCase() === "local") {
				deleteBinding(sessionId);
				try {
					const res = await syncDaemonWorkspaceForSession(sessionId, { login: "", path: "" }, displayTitle);
					return { kind: "success", text: `Thread ${res.threadId} 已切回本机工作区。` };
				} catch (error) {
					return { kind: "error", text: `切回本机失败：${String(error?.message || error)}` };
				}
			}

			const colon = raw.indexOf(":");
			if (colon >= 0) {
				const machineName = raw.slice(0, colon).trim();
				const path = raw.slice(colon + 1).trim();
				if (!path.startsWith("/") && !path.startsWith("~")) {
					return { kind: "error", text: "路径需为绝对路径或 ~ 开头，例如 /machine sii2:/root" };
				}
				const known = machines.machines.find((m) => m.name === machineName);
				const login = known ? known.login : machineName;
				if (known) {
					setBinding(sessionId, { machine: machineName, proj: "", dir: "", legacyPath: path });
				} else {
					deleteBinding(sessionId);
				}
				try {
					const res = await syncDaemonWorkspaceForSession(sessionId, { login, path }, displayTitle);
					const resolved = res.state?.resolved_path || path;
					return {
						kind: "success",
						text: login
							? `Thread ${res.threadId} 已切到远程工作区 ${login}:${resolved}`
							: `Thread ${res.threadId} 已切回本机工作区`,
					};
				} catch (error) {
					return { kind: "error", text: `切换失败：${String(error?.message || error)}` };
				}
			}

			const machine = machines.machines.find((entry) => entry.name === raw);
			if (!machine) {
				/* 未在静态 JSON 预设里时，尝试直接作为在线 worker login 连接 */
				try {
					deleteBinding(sessionId);
					const res = await syncDaemonWorkspaceForSession(sessionId, { login: raw, path: "~" }, displayTitle);
					const resolved = res.state?.resolved_path || "~";
					return { kind: "success", text: `Thread ${res.threadId} 已切到在线机器 ${raw}:${resolved}` };
				} catch {
					return {
						kind: "error",
						text: `未找到预设或在线机器 ${raw}（预设：${machines.machines.map((m) => m.name).join(", ")}；也可用 /workspace 查看在线 worker）`,
					};
				}
			}
			setBinding(sessionId, { machine: machine.name, proj: "", dir: "", legacyPath: "" });
			const selection = resolveSessionWorkspace(sessionId);
			try {
				await syncDaemonWorkspaceForSession(
					sessionId,
					{ login: selection?.login || "", path: selection?.root || "" },
					displayTitle,
				);
			} catch (error) {
				return { kind: "error", text: `已保存预设但同步 daemon 失败：${String(error?.message || error)}` };
			}
			return {
				kind: "success",
				text:
					`已切到 ${describeSelection(selection)}\n` +
					`（proj=${machine.default_proj}；换项目用 /proj，进子目录用 /proj ${machine.default_proj}/子目录）`,
			};
		},
	});

	/* ------------------------------------------------------------ /proj */
	ctx.commands.register({
		name: "proj",
		description: "在当前预设机器下选择 proj（项目）与子目录，并同步到当前 Thread",
		input: { hint: "<proj>[/子目录] / add <名字>=<路径> / 留空列出", attachments: false },
		handler: async ({ agent, rawInput }) => {
			const sessionId = String(agent.session.id ?? "");
			const displayTitle = String(agent.session.header?.title ?? "").trim();
			const binding = currentBinding(sessionId);
			const machines = listMachines();
			const machine = machines.machines.find((entry) => entry.name === binding.machine);
			if (!machine) return { kind: "error", text: `当前机器 ${binding.machine} 不在预设配置里（可直接用 /workspace <login>:<path>）` };
			const raw = String(rawInput ?? "").trim();

			if (raw.length === 0) {
				const lines = [`机器 ${machine.name} 的 proj（默认 ${machine.default_proj}）：`];
				for (const proj of machine.projs) {
					const mark = proj.name === (binding.proj || machine.default_proj) ? "●" : "○";
					lines.push(`${mark} ${proj.name} → ${proj.path}${proj.default_dir !== "." ? `（默认进 ${proj.default_dir}）` : ""}`);
				}
				lines.push("", "用法：/proj data  |  /proj data/exp/0712  |  /proj add exp=/root/exp");
				return { kind: "success", text: lines.join("\n") };
			}

			if (raw.startsWith("add ")) {
				const spec = raw.slice(4).trim();
				const eq = spec.indexOf("=");
				if (eq <= 0) return { kind: "error", text: "用法：/proj add <名字>=<绝对路径>" };
				const projName = spec.slice(0, eq).trim();
				const projPath = spec.slice(eq + 1).trim();
				if (!projPath.startsWith("/")) return { kind: "error", text: "proj 路径要绝对路径" };
				const result = upsertProj(machine.name, projName, projPath);
				if (!result.ok) return { kind: "error", text: `写入配置失败：${result.error}` };
				return {
					kind: "success",
					text: `${result.existed ? "已更新" : "已新增"} proj：${machine.name}/${projName} → ${projPath}\n用 /proj ${projName} 切过去`,
				};
			}

			const slash = raw.indexOf("/");
			const projName = slash < 0 ? raw : raw.slice(0, slash);
			const dir = slash < 0 ? "" : raw.slice(slash + 1);
			const proj = machine.projs.find((entry) => entry.name === projName);
			if (!proj) {
				return { kind: "error", text: `机器 ${machine.name} 没有 proj ${projName}（已有：${machine.projs.map((p) => p.name).join(", ")}）` };
			}
			const prevBinding = getBinding(sessionId);
			try {
				normalizeDir(dir);
			} catch (error) {
				return { kind: "error", text: String(error?.message || error) };
			}
			setBinding(sessionId, { machine: machine.name, proj: projName, dir, legacyPath: "" });
			try {
				const selection = resolveSessionWorkspace(sessionId);
				await syncDaemonWorkspaceForSession(
					sessionId,
					{ login: selection?.login || "", path: selection?.root || "" },
					displayTitle,
				);
				return { kind: "success", text: `当前 Thread 已切到 ${describeSelection(selection)}` };
			} catch (error) {
				if (prevBinding) setBinding(sessionId, prevBinding);
				else deleteBinding(sessionId);
				return { kind: "error", text: String(error?.message || error) };
			}
		},
	});

	/* ----------------------------------------------------------- /usage */
	ctx.commands.register({
		name: "usage",
		description: "看当前 Thread 的上下文占用与 token 花费",
		handler: async ({ agent }) => {
			const sessionId = String(agent.session.id ?? "");
			const config = labConfig();
			const identity = mbotIdentity(sessionId, config);
			let link;
			try {
				link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
				const auth = await authenticateDsh(link, {
					clientId: identity.clientId,
					config,
					dshSessionId: sessionId,
					threadTitle: identity.threadTitle,
					/* 空白草稿不提前创建 daemon Thread，避免产生无消息的 `dsh-xxx` 空线程。 */
					ensureThread: Boolean(identity.pinnedThreadId),
					timeoutMs: 10_000,
				});
				if (!auth.threadId || !auth.kernelSessionId) {
					return {
						kind: "success",
						text: "当前是空白会话，发送第一条消息后即可查看上下文与 token 用量。",
					};
				}
				const sid = auth.kernelSessionId;
				const result = await link.request(
					"get_token_usage",
					{ client_id: identity.clientId, session_id: sid },
					{ timeoutMs: 10_000 },
				);
				const usage = result?.usage ?? {};
				if (Number(usage.call_count) === 0 && Number(usage.total_tokens) === 0) {
					return {
						kind: "success",
						text:
							`daemon 里这个 Thread 当前未热加载（空闲淘汰），暂未统计实时上下文窗口。\n` +
							`Thread ID：${auth.threadId || identity.sessionId}（Principal: ${auth.ownerRef}）`,
					};
				}
				const current = Number(usage.context_window_current_tokens) || 0;
				const max = Number(usage.context_window_max_tokens) || 0;
				const percent = max > 0 ? ((current / max) * 100).toFixed(1) : "?";
				const thousand = (value) => Number(value || 0).toLocaleString("en-US");
				const lines = [
					`上下文：${thousand(current)} / ${thousand(max)} tok（${percent}%）`,
					`累计：输入 ${thousand(usage.prompt_tokens)} / 输出 ${thousand(usage.completion_tokens)} / 总计 ${thousand(usage.total_tokens)} tok`,
					`缓存命中：${thousand(usage.prompt_cache_hit_tokens)} tok，调用 ${usage.call_count ?? 0} 次`,
				];
				if (usage.cost_yuan !== undefined) lines.push(`花费：¥${Number(usage.cost_yuan).toFixed(4)}`);
				lines.push(`Thread：${auth.threadId}（Principal: ${auth.ownerRef}）`);
				return { kind: "success", text: lines.join("\n") };
			} catch (error) {
				return { kind: "error", text: `读 daemon 用量失败：${String(error?.message || error)}` };
			} finally {
				link?.close();
			}
		},
	});
}
