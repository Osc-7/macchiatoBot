/**
 * 会话工作区文件通道：把 daemon 的 `tool_exec(bash)` 当成按 Principal + Thread 隔离的文件读取通道。
 *
 * - 远程 Thread（`login` 非空）：路由到该 Thread 绑定的 `macchiato-remote` worker；
 *   worker 离线时立刻报错，不阻塞 40 秒重连。
 * - 本机 Thread（`login` 为空）：在当前 Principal 的隔离 `os_user` 会话上下文中执行，
 *   避免 DSH 侧栏裸露宿主机 `/home/ubuntu` 造成目录不对口或跨 Principal 越权。
 *
 * 每条 unix socket 连接串行收发，这里用 promise 链做互斥，避免并发读互相串帧。
 */
import { MbotError, MbotLink, authenticateDsh } from "./wire.js";
import { labConfig, mbotIdentity } from "./config.js";

/** key（DSH sessionId）→ 已绑定的文件通道。 */
const POOL = new Map();

class SessionFsChannel {
	constructor(link, clientId, sessionId, signature, { login = "", targetPath = "" } = {}) {
		this.link = link;
		this.clientId = clientId;
		this.sessionId = sessionId;
		this.signature = signature;
		this.login = String(login || "").trim();
		this.targetPath = String(targetPath || "").trim() || "~";
		this.chain = Promise.resolve();
	}

	/** 串行执行一条脚本，返回 stdout。 */
	run(script, { timeoutMs = 60_000 } = {}) {
		const next = this.chain.then(() => this.#exec(script, timeoutMs, true));
		this.chain = next.catch(() => {});
		return next;
	}

	async #ensureRemoteOpen() {
		if (!this.login) return;
		const used = await this.link.request(
			"remote_workspace_use",
			{ client_id: this.clientId, login: this.login, path: this.targetPath, profile: "dev" },
			{ timeoutMs: 40_000 },
		);
		if (used && used.ok === false) {
			throw new MbotError(`${this.login} 拒绝工作区 ${this.targetPath}`, {
				code: "WORKSPACE_REMOTE_FAILED",
			});
		}
	}

	async #exec(script, timeoutMs, allowReopen) {
		const response = await this.link.request(
			"tool_exec",
			{
				/* daemon 用 params.client_id 找 active_session；漏了会跑偏到默认会话。 */
				client_id: this.clientId,
				session_id: this.sessionId,
				tool: "bash",
				args: {
					command: script,
					description: "dsh workspace-files",
					timeout_seconds: Math.max(5, Math.ceil(timeoutMs / 1000)),
				},
			},
			{ timeoutMs },
		);
		const data = response?.data;
		/* Fail-closed：预期跑在远程 worker 但 daemon 静默回退到了云端本机（如租约过期或重启后未挂载）。 */
		if (this.login && data && typeof data === "object" && data.remote === false) {
			if (allowReopen) {
				await this.#ensureRemoteOpen();
				return this.#exec(script, timeoutMs, false);
			}
			throw new MbotError(`远程机器 ${this.login} 的工作区会话已过期或未就绪，请点击刷新或重新 /workspace ${this.login}`, {
				code: "WORKSPACE_REMOTE_OFFLINE",
			});
		}
		const stdout = typeof data === "string" ? data : String(data?.stdout ?? "");
		if (response?.success === false) {
			const stderr = typeof data === "object" && data !== null ? String(data.stderr ?? "") : "";
			throw new MbotError(stderr.trim() || String(response?.message || "工作区命令失败"), {
				code: "WORKSPACE_FS_FAILED",
			});
		}
		return stdout;
	}

	close() {
		try {
			this.link.close();
		} catch {
			/* ignore */
		}
	}
}

/**
 * 获取一条绑定到指定 DSH 会话（及其 Principal / Thread / 远程或本机工作区）的文件通道。
 *
 * @param {object} params
 * @param {string} params.key - DSH sessionId
 * @param {string} [params.login] - 远程机器登录名（空 = Principal 本机隔离工作区）
 * @param {string} [params.path] - 远端或本机目标根目录
 * @param {boolean} [params.force] - 忽略缓存重建连接
 */
export async function sessionChannel({ key, login = "", path = "", force = false }) {
	const cacheKey = String(key ?? "").trim();
	if (!cacheKey) return null;
	const cleanLogin = String(login ?? "").trim();
	const cleanPath = String(path ?? "").trim();
	const config = labConfig();
	if (config.canned) return null;
	const identity = mbotIdentity(cacheKey, config);
	const signature = `${config.externalId || "default"}|${identity.pinnedThreadId || "active"}|${cleanLogin}:${cleanPath}`;

	const existing = POOL.get(cacheKey);
	if (!force && existing && existing.signature === signature && !existing.link.closed) {
		return existing;
	}
	if (existing) {
		existing.close();
		POOL.delete(cacheKey);
	}

	const clientId = `${identity.clientId}:fs`;
	const link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
	try {
		const auth = await authenticateDsh(link, {
			clientId,
			config,
			dshSessionId: cacheKey,
			threadTitle: identity.threadTitle,
			/* 仅为已有映射（或显式切远程）的会话绑定 Thread；空白草稿复用已有活跃 Thread，不刷空 Thread。 */
			ensureThread: Boolean(identity.pinnedThreadId || cleanLogin),
			timeoutMs: 20_000,
		});
		if (!auth.threadId || !auth.kernelSessionId) {
			throw new MbotError("请先发送一条消息创建会话后再浏览工作区文件", {
				code: "WORKSPACE_NO_THREAD",
			});
		}
		const resolvedSessionId = auth.kernelSessionId;
		if (cleanLogin) {
			const status = await link.request(
				"remote_workspace_status",
				{ client_id: clientId, session_id: resolvedSessionId },
				{ timeoutMs: 15_000 },
			);
			const curState = status?.state;
			const targetPath = cleanPath || "~";
			if (status?.active === true && curState?.login === cleanLogin && status?.worker_online === false) {
				throw new MbotError(`远程机器 ${cleanLogin} 当前离线，暂时无法浏览其工作区文件`, {
					code: "WORKSPACE_REMOTE_OFFLINE",
				});
			}
			const expiresAt = Number(curState?.expires_at ?? 0);
			const leaseExpired = Number.isFinite(expiresAt) && expiresAt > 0 && expiresAt * 1000 <= Date.now() + 15_000;
			const alreadyActive =
				!leaseExpired &&
				status?.active === true &&
				status?.worker_online === true &&
				curState?.login === cleanLogin &&
				(curState?.resolved_path === targetPath || curState?.requested_path === targetPath);
			if (!alreadyActive) {
				const used = await link.request(
					"remote_workspace_use",
					{ client_id: clientId, login: cleanLogin, path: targetPath, profile: "dev" },
					{ timeoutMs: 40_000 },
				);
				if (used && used.ok === false) {
					throw new MbotError(`${cleanLogin} 拒绝工作区 ${targetPath}`, {
						code: "WORKSPACE_REMOTE_FAILED",
					});
				}
			}
		}
		const channel = new SessionFsChannel(link, clientId, resolvedSessionId, signature, {
			login: cleanLogin,
			targetPath: cleanPath || "~",
		});
		POOL.set(cacheKey, channel);
		return channel;
	} catch (error) {
		link.close();
		throw error;
	}
}

/** 会话切换工作区/Thread/Principal 时释放对应文件通道。 */
export function releaseChannel(key) {
	if (!key) {
		for (const ch of POOL.values()) ch.close();
		POOL.clear();
		return;
	}
	const existing = POOL.get(String(key));
	if (existing) {
		existing.close();
		POOL.delete(String(key));
	}
}
