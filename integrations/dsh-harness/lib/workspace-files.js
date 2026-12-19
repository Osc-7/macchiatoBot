/**
 * 统一工作区文件读取实现（本机 Principal 隔离目录 + 远端 macOS/Linux worker）：
 *
 * 覆写官方 `workspaceFiles` 服务的读/列/stat 方法：
 *   - 远程 Thread：走 daemon `tool_exec(bash)` 在绑定的 `macchiato-remote` worker 上执行
 *     跨平台 `python3` 脚本（兼容 macOS BSD 与 Linux GNU）；worker 离线时立即给出明确提示。
 *   - 本机 Thread：走 daemon `tool_exec(bash)` 在当前 Principal 的隔离 `os_user` 工作区中执行，
 *     与 agent 实际工作目录及上传附件 `uploads/dsh/` 对齐，避免裸露宿主机 `/home/ubuntu`。
 *   - 所有方法统一通过 `resolveWorkspaceTargetPath` 剥离 DSH 默认本地根前缀并防止相对路径越界。
 *
 * 注意：不能用 `#private` 字段或依赖 `this` —— cordis 服务代理会把 `this` 换成 shadow 对象。
 */
import { RemoteError } from "@deepseek-ai/dsh-typert-protocol";
import {
	labConfig,
	mbotIdentity,
	onPinnedThreadChange,
	readDshPrincipalState,
	readPinnedThreadMap,
} from "./lab/config.js";
import { releaseChannel, sessionChannel } from "./lab/remote-fs.js";
import { MbotLink, authenticateDsh } from "./lab/wire.js";
import {
	buildListScript,
	buildProbeRootScript,
	buildReadAllScript,
	buildReadBytesScript,
	buildReadScript,
	buildFindScript,
	buildStatScript,
	collectSessionWorkspaces,
	computeListRelativePath,
	parseJsonResult,
	resolveRelatedTargetPath,
	resolveWorkspaceTargetPath,
} from "./lab/workspace-fs-scripts.js";
import { getBinding, readBindings, resolveSessionWorkspace } from "./lab/workspace-model.js";

/** sessionId → { at, value: { mode, login, root, online } } TTL cache. */
const WORKSPACE_CACHE = new Map();
/** sessionId → 并发探测中的 Promise，避免页面重载/多标签同时触发重复 probe。 */
const WORKSPACE_INFLIGHT = new Map();
const WORKSPACE_TTL_MS = 30_000;

/** 行内相对路径 not-found 时的后缀搜索缓存（sid|root|home|suffix → { at, value }）。 */
const SUFFIX_LOOKUP_CACHE = new Map();
const SUFFIX_LOOKUP_TTL_MS = 60_000;
const SUFFIX_LOOKUP_MAX = 200;
const SUFFIX_FIND_MAX_DEPTH = 8;
const SUFFIX_FIND_BUDGET_MS = 5_000;
const SUFFIX_FIND_EXEC_TIMEOUT_MS = 9_000;

export function invalidateRemoteWorkspaceCache(sessionId) {
	if (!sessionId) {
		WORKSPACE_CACHE.clear();
		WORKSPACE_INFLIGHT.clear();
		SUFFIX_LOOKUP_CACHE.clear();
		releaseChannel();
	} else {
		const sid = String(sessionId);
		WORKSPACE_CACHE.delete(sid);
		WORKSPACE_INFLIGHT.delete(sid);
		for (const key of [...SUFFIX_LOOKUP_CACHE.keys()]) {
			if (key.startsWith(`${sid}\u0000`)) SUFFIX_LOOKUP_CACHE.delete(key);
		}
		releaseChannel(sid);
	}
}

onPinnedThreadChange((sessionId) => {
	invalidateRemoteWorkspaceCache(sessionId);
});

async function probeWorkspaceTarget(sid, config) {
	/* 显式本地三层绑定（/machine）优先。 */
	if (getBinding(sid)) {
		try {
			const selection = resolveSessionWorkspace(sid);
			if (selection && selection.login) {
				const val = { mode: "remote", login: String(selection.login), root: String(selection.root || "~"), online: true };
				WORKSPACE_CACHE.set(sid, { at: Date.now(), value: val });
				return val;
			}
		} catch {
			/* fall through to daemon status */
		}
	}

	const identity = mbotIdentity(sid, config);
	/* 尚未发消息建链的空白草稿没有对应的 daemon Thread，不得借用主对话 active_thread_id，也不写入缓存。 */
	if (!identity.pinnedThreadId) {
		return { mode: "none", login: "", root: "", online: false };
	}
	const clientId = `${identity.clientId}:fs-probe`;
	let link;
	try {
		link = await MbotLink.open(config.socket, { timeoutMs: 3_000 });
		const auth = await authenticateDsh(link, {
			clientId,
			config,
			dshSessionId: sid,
			threadTitle: identity.threadTitle,
			ensureThread: true,
			timeoutMs: 8_000,
		});
		if (!auth.threadId || !auth.kernelSessionId) {
			return { mode: "none", login: "", root: "", online: false };
		}
		const status = await link.request(
			"remote_workspace_status",
			{ client_id: clientId, session_id: auth.kernelSessionId },
			{ timeoutMs: 8_000 },
		);
		const st = status?.state;
		if (status?.active === true && st?.login) {
			const val = {
				mode: "remote",
				login: String(st.login),
				root: String(st.resolved_path || st.requested_path || "/"),
				online: status?.worker_online !== false,
			};
			WORKSPACE_CACHE.set(sid, { at: Date.now(), value: val });
			return val;
		}
	} finally {
		link?.close();
	}

	/* 本机 Thread：通过 Principal 隔离会话探测真实主目录（如 `/home/m_principal_...`）。 */
	const channel = await sessionChannel({ key: sid, login: "", path: "" });
	if (!channel) return { mode: "none", login: "", root: "", online: false };
	const probed = parseJsonResult(await channel.run(buildProbeRootScript(), { timeoutMs: 15_000 }));
	if (!probed?.ok || !probed.root) {
		throw new RemoteError("workspace-file/unavailable", "无法解析当前 Principal 的本机工作区目录", {});
	}
	const val = { mode: "local", login: "", root: String(probed.root), online: true };
	WORKSPACE_CACHE.set(sid, { at: Date.now(), value: val });
	return val;
}

/** 探测当前 DSH 会话对应的真实目标工作区（带 TTL 缓存与并发 in-flight 合并）。 */
async function resolveWorkspaceTarget(sessionId) {
	const sid = String(sessionId ?? "").trim();
	if (!sid) return null;
	const config = labConfig();
	if (config.canned) return null;

	const cached = WORKSPACE_CACHE.get(sid);
	if (cached && Date.now() - cached.at < WORKSPACE_TTL_MS) return cached.value;

	const inflight = WORKSPACE_INFLIGHT.get(sid);
	if (inflight) return inflight;

	const promise = probeWorkspaceTarget(sid, config).finally(() => {
		if (WORKSPACE_INFLIGHT.get(sid) === promise) {
			WORKSPACE_INFLIGHT.delete(sid);
		}
	});
	WORKSPACE_INFLIGHT.set(sid, promise);
	return promise;
}

/** 供 `/mbot-auth/session-workspaces` 返回当前 Principal 各会话的轻量工作区元数据（纯本地映射与缓存读取，零 IPC）。 */
export function listSessionWorkspaces() {
	return collectSessionWorkspaces({
		pinned: readPinnedThreadMap(),
		activePrincipal: String(readDshPrincipalState()?.principalId || "").trim(),
		cache: WORKSPACE_CACHE,
		ttlMs: WORKSPACE_TTL_MS,
		bindings: readBindings(),
		resolveBinding: (sid) => resolveSessionWorkspace(sid),
	});
}

/** 供 `/mbot-auth/workspace-root` 返回给前端文件面板顶部路径栏展示的真实工作区描述。 */
export async function describeWorkspaceTarget(sessionId, { refresh = false } = {}) {
	const sid = String(sessionId ?? "").trim();
	if (!sid) return { mode: "none", login: "", root: "", online: false, display: "" };
	if (refresh) {
		WORKSPACE_CACHE.delete(sid);
		WORKSPACE_INFLIGHT.delete(sid);
	}
	const target = await resolveWorkspaceTarget(sid);
	if (!target || target.mode === "none" || !target.root) {
		return { mode: "none", login: "", root: "", online: false, display: "" };
	}
	if (target.mode === "remote" && target.login) {
		const suffix = target.online === false ? "（离线）" : "";
		return {
			...target,
			display: `${target.login}:${target.root}${suffix}`,
		};
	}
	return {
		...target,
		display: target.root,
	};
}

/** 供 `/mbot-auth/file-download` 读取本机隔离工作区或远程 worker 文件原始字节。 */
export async function readWorkspaceFileBytes(sessionId, requestedPath, { maxBytes = 64 * 1024 * 1024 } = {}) {
	const sid = String(sessionId ?? "").trim();
	const rawPath = String(requestedPath ?? "").trim();
	if (!sid || !rawPath) {
		throw new RemoteError("workspace-file/not-found", "缺少会话或文件路径", {});
	}
	const workspace = await resolveWorkspaceTarget(sid);
	if (!workspace) {
		throw new RemoteError("workspace-file/unavailable", "工作区文件服务不可用", {});
	}
	const target = mapTargetPath(null, rawPath, workspace);
	const res = await runScript(sid, workspace, buildReadAllScript(target, maxBytes), 90_000);
	if (!res?.ok) throwForScriptError(res, rawPath, workspace, maxBytes);
	const absolutePath = String(res.absolutePath || target);
	const slashAt = Math.max(absolutePath.lastIndexOf("/"), absolutePath.lastIndexOf("\\"));
	const fileName = slashAt === -1 ? absolutePath : absolutePath.slice(slashAt + 1);
	const bytes = Buffer.from(String(res.data ?? ""), "base64");
	return {
		absolutePath,
		fileName: fileName || "download.bin",
		bytes,
		size: Number(res.size) || bytes.length,
		mtime: Number(res.mtime) || 0,
	};
}

function assertWorkspaceAvailable(workspace) {
	if (workspace.mode === "none") {
		throw new RemoteError("workspace-file/unavailable", "请先发送一条消息创建会话后再浏览工作区文件", {});
	}
	if (workspace.mode === "remote" && workspace.online === false) {
		throw new RemoteError(
			"workspace-file/unavailable",
			`远程机器 ${workspace.login} 当前离线，暂时无法浏览其工作区文件`,
			{ login: workspace.login },
		);
	}
}

async function runScript(sessionId, workspace, script, timeoutMs) {
	assertWorkspaceAvailable(workspace);
	const runOnce = async (force) => {
		const channel = await sessionChannel({
			key: sessionId,
			login: workspace.login,
			path: workspace.root,
			force,
		});
		if (!channel) {
			throw new RemoteError("workspace-file/unavailable", "工作区文件通道不可用", {});
		}
		return parseJsonResult(await channel.run(script, { timeoutMs }));
	};
	try {
		return await runOnce(false);
	} catch (error) {
		if (error instanceof RemoteError) throw error;
		if (error?.code === "WORKSPACE_REMOTE_OFFLINE" || error?.code === "WORKSPACE_NO_THREAD") {
			throw new RemoteError("workspace-file/unavailable", String(error.message), {});
		}
		/* 连接空闲断开时重建重试一次。 */
		if (error?.code === "MBOT_LINK_CLOSED" || error?.code === "MBOT_STREAM_CLOSED" || error?.code === "MBOT_SOCKET_ERROR") {
			try {
				return await runOnce(true);
			} catch (retryErr) {
				throw new RemoteError("workspace-file/unavailable", String(retryErr?.message || retryErr), {});
			}
		}
		throw new RemoteError("workspace-file/unavailable", String(error?.message || error), {});
	}
}

function mapTargetPath(workspaceFileScope, requestedPath, workspace) {
	assertWorkspaceAvailable(workspace);
	try {
		return resolveWorkspaceTargetPath({
			requestedPath,
			workspaceRoot: workspaceFileScope?.workspaceRoot ?? "",
			targetRoot: workspace.root,
		});
	} catch (error) {
		if (error?.code === "PATH_ESCAPE") {
			throw new RemoteError("workspace-file/forbidden", String(error.message), { path: String(requestedPath ?? "") });
		}
		throw new RemoteError("workspace-file/unavailable", String(error?.message || error), { path: String(requestedPath ?? "") });
	}
}

function throwForScriptError(res, displayPath, workspace, fallbackLimit) {
	const hostLabel = workspace.mode === "remote" ? `（${workspace.login}）` : "";
	switch (res?.code) {
		case "not_found":
			throw new RemoteError("workspace-file/not-found", `"${displayPath}" 不存在${hostLabel}`, { path: displayPath });
		case "not_file":
			throw new RemoteError("workspace-file/not-regular-file", `"${displayPath}" 不是普通文件`, { path: displayPath, kind: "other" });
		case "not_dir":
			throw new RemoteError("workspace-file/not-directory", `"${displayPath}" 不是目录`, { path: displayPath, kind: "file" });
		case "not_text":
			throw new RemoteError("workspace-file/not-text", `"${displayPath}" 是二进制文件`, { path: displayPath });
		case "too_large":
			throw new RemoteError(
				"workspace-file/too-large",
				`"${displayPath}" 超过大小上限（${res.limit ?? fallbackLimit} 字节）`,
				{ path: displayPath, limit: Number(res.limit ?? fallbackLimit) || fallbackLimit },
			);
		case "forbidden":
			throw new RemoteError("workspace-file/forbidden", `无权限访问 "${displayPath}"${hostLabel}`, { path: displayPath });
		case "no_python":
			throw new RemoteError("workspace-file/unavailable", `目标机器${hostLabel}未安装 python3/python，无法读取文件`, {});
		default:
			throw new RemoteError("workspace-file/unavailable", `读取 "${displayPath}" 失败${hostLabel}`, { path: displayPath });
	}
}

function stripDotSlashForSuffix(value) {
	return String(value ?? "").replace(/\\/g, "/").replace(/^(?:\.\/)+/, "");
}

/** 只对相对路径 / `~/` 路径生成后缀候选；绝对路径按精确语义处理，不猜。 */
function suffixCandidateFor(requestedPath) {
	const raw = String(requestedPath ?? "").trim();
	if (!raw) return null;
	const normalized = raw.replace(/\\/g, "/");
	if (normalized.startsWith("~/")) {
		const suffix = stripDotSlashForSuffix(normalized.slice(2)).replace(/^\/+/, "");
		return suffix.includes("/") ? { homeRelative: true, suffix } : null;
	}
	if (normalized.startsWith("/") || normalized.startsWith("~")) return null;
	const suffix = stripDotSlashForSuffix(normalized).replace(/^\/+/, "");
	return suffix.includes("/") ? { homeRelative: false, suffix } : null;
}

async function lookupSuffixInWorkspace(sid, workspace, requestedPath) {
	const cand = suffixCandidateFor(requestedPath);
	if (!cand) return null;
	const key = `${sid}\u0000${workspace.root}\u0000${cand.homeRelative ? "~" : ""}\u0000${cand.suffix}`;
	const now = Date.now();
	const hit = SUFFIX_LOOKUP_CACHE.get(key);
	if (hit && now - hit.at < SUFFIX_LOOKUP_TTL_MS) return hit.value;
	let value = null;
	try {
		const res = await runScript(
			sid,
			workspace,
			buildFindScript(
				cand.homeRelative ? "~" : workspace.root,
				cand.suffix,
				SUFFIX_FIND_MAX_DEPTH,
				SUFFIX_FIND_BUDGET_MS,
			),
			SUFFIX_FIND_EXEC_TIMEOUT_MS,
		);
		if (res?.ok && Array.isArray(res.matches)) {
			const matches = res.matches.map((item) => String(item)).filter(Boolean);
			if (matches.length === 1) value = { path: matches[0], matches };
			else if (matches.length > 1) value = { path: null, matches };
		}
	} catch {
		value = null;
	}
	SUFFIX_LOOKUP_CACHE.set(key, { at: now, value });
	if (SUFFIX_LOOKUP_CACHE.size > SUFFIX_LOOKUP_MAX) {
		const oldest = SUFFIX_LOOKUP_CACHE.keys().next().value;
		if (oldest !== undefined) SUFFIX_LOOKUP_CACHE.delete(oldest);
	}
	return value;
}

function throwAmbiguousSuffix(displayPath, workspace, lookup) {
	const hostLabel = workspace.mode === "remote" ? `（${workspace.login}）` : "";
	const shown = lookup.matches.slice(0, 3).join("、");
	const more = lookup.matches.length > 3 ? " …" : "";
	throw new RemoteError(
		"workspace-file/not-found",
		`"${displayPath}" 不存在${hostLabel}；按后缀匹配到多个文件：${shown}${more}`,
		{ path: String(displayPath), candidates: lookup.matches.slice(0, 20) },
	);
}

/** 唯一匹配返回新 target 绝对路径；多个匹配抛 not-found（带候选）；无匹配返回 null。 */
async function resolveWithSuffixFallback(sid, workspace, requestedPath, lookup) {
	if (!lookup) return null;
	if (lookup.path) return lookup.path;
	if (lookup.matches?.length > 1) throwAmbiguousSuffix(requestedPath, workspace, lookup);
	return null;
}

/**
 * 在官方 `workspaceFiles` 服务实例上安装统一覆盖（本机 Principal 隔离 + 远端 macOS/Linux）。
 * @param service - 已被 cordis 注册的 `workspaceFiles` 服务实例
 */
export function installRemoteWorkspaceFiles(service) {
	const config = service.config ?? {};
	const maxBytes = Number(config.maxBytes) || 2 * 1024 * 1024;
	const maxFileBytes = Number(config.maxFileBytes) || 32 * 1024 * 1024;
	const maxLines = Number(config.maxLines) || 5000;
	const maxEntries = Number(config.maxEntries) || 2000;

	/** 官方实现仅在 `LAB_MBOT_MODE=canned` 离线模式下兜底使用。 */
	const base = {
		read: service.read.bind(service),
		readBytes: service.readBytes.bind(service),
		readAll: service.readAll.bind(service),
		readRelated: service.readRelated.bind(service),
		stat: service.stat.bind(service),
		list: service.list.bind(service),
	};

	const overrides = {
		async read(workspaceFileScope, path, range, signal) {
			const sid = String(workspaceFileScope?.sessionId ?? "");
			const workspace = await resolveWorkspaceTarget(sid);
			if (!workspace) return base.read(workspaceFileScope, path, range, signal);
			let target = mapTargetPath(workspaceFileScope, path, workspace);
			const limit = Math.min(Number(range?.limit ?? maxLines) || maxLines, maxLines);
			const offset = Math.max(1, Number(range?.offset ?? 1) || 1);
			let res = await runScript(sid, workspace, buildReadScript(target, offset, limit, maxBytes), 60_000);
			if (res?.code === "not_found") {
				const lookup = await lookupSuffixInWorkspace(sid, workspace, path);
				const resolved = await resolveWithSuffixFallback(sid, workspace, path, lookup);
				if (resolved) {
					target = resolved;
					res = await runScript(sid, workspace, buildReadScript(target, offset, limit, maxBytes), 60_000);
				}
			}
			if (!res?.ok) throwForScriptError(res, String(path ?? target), workspace, maxBytes);
			const text = Buffer.from(String(res.textB64 ?? ""), "base64").toString("utf8");
			const size = Number(res.size) || 0;
			const mtime = Number(res.mtime) || 0;
			return {
				absolutePath: String(res.absolutePath || target),
				version: `${mtime}-${size}`,
				bytes: size,
				offset,
				text,
				lines: Number(res.lines) || 0,
				eof: Boolean(res.eof),
			};
		},

		async readBytes(workspaceFileScope, path, range, signal) {
			const sid = String(workspaceFileScope?.sessionId ?? "");
			const workspace = await resolveWorkspaceTarget(sid);
			if (!workspace) return base.readBytes(workspaceFileScope, path, range, signal);
			let target = mapTargetPath(workspaceFileScope, path, workspace);
			const offset = Math.max(0, Number(range?.offset ?? 0) || 0);
			const length = Math.min(Number(range?.length ?? maxBytes) || maxBytes, maxBytes);
			let res = await runScript(sid, workspace, buildReadBytesScript(target, offset, length), 60_000);
			if (res?.code === "not_found") {
				const lookup = await lookupSuffixInWorkspace(sid, workspace, path);
				const resolved = await resolveWithSuffixFallback(sid, workspace, path, lookup);
				if (resolved) {
					target = resolved;
					res = await runScript(sid, workspace, buildReadBytesScript(target, offset, length), 60_000);
				}
			}
			if (!res?.ok) throwForScriptError(res, String(path ?? target), workspace, maxBytes);
			const size = Number(res.size) || 0;
			const mtime = Number(res.mtime) || 0;
			return {
				absolutePath: String(res.absolutePath || target),
				version: `${mtime}-${size}`,
				bytes: size,
				offset,
				data: String(res.data ?? ""),
				eof: Boolean(res.eof),
			};
		},

		async readAll(workspaceFileScope, path, signal) {
			const sid = String(workspaceFileScope?.sessionId ?? "");
			const workspace = await resolveWorkspaceTarget(sid);
			if (!workspace) return base.readAll(workspaceFileScope, path, signal);
			let target = mapTargetPath(workspaceFileScope, path, workspace);
			let res = await runScript(sid, workspace, buildReadAllScript(target, maxFileBytes), 90_000);
			if (res?.code === "not_found") {
				const lookup = await lookupSuffixInWorkspace(sid, workspace, path);
				const resolved = await resolveWithSuffixFallback(sid, workspace, path, lookup);
				if (resolved) {
					target = resolved;
					res = await runScript(sid, workspace, buildReadAllScript(target, maxFileBytes), 90_000);
				}
			}
			if (!res?.ok) throwForScriptError(res, String(path ?? target), workspace, maxFileBytes);
			const size = Number(res.size) || 0;
			const mtime = Number(res.mtime) || 0;
			return {
				absolutePath: String(res.absolutePath || target),
				version: `${mtime}-${size}`,
				bytes: size,
				offset: 0,
				data: String(res.data ?? ""),
				eof: true,
			};
		},

		async readRelated(workspaceFileScope, path, relativePath, signal) {
			const sid = String(workspaceFileScope?.sessionId ?? "");
			const workspace = await resolveWorkspaceTarget(sid);
			if (!workspace) return base.readRelated(workspaceFileScope, path, relativePath, signal);
			assertWorkspaceAvailable(workspace);
			let target;
			try {
				target = resolveRelatedTargetPath({
					baseFilePath: path,
					relativePath,
					workspaceRoot: workspaceFileScope?.workspaceRoot ?? "",
					targetRoot: workspace.root,
				});
			} catch (error) {
				throw new RemoteError("workspace-file/forbidden", String(error?.message || error), { path: String(relativePath ?? "") });
			}
			const res = await runScript(sid, workspace, buildReadAllScript(target, maxFileBytes), 90_000);
			if (!res?.ok) throwForScriptError(res, target, workspace, maxFileBytes);
			const size = Number(res.size) || 0;
			const mtime = Number(res.mtime) || 0;
			return {
				absolutePath: String(res.absolutePath || target),
				version: `${mtime}-${size}`,
				bytes: size,
				offset: 0,
				data: String(res.data ?? ""),
				eof: true,
			};
		},

		async stat(workspaceFileScope, path, signal) {
			const sid = String(workspaceFileScope?.sessionId ?? "");
			const workspace = await resolveWorkspaceTarget(sid);
			if (!workspace) return base.stat(workspaceFileScope, path, signal);
			let target = mapTargetPath(workspaceFileScope, path, workspace);
			let res = await runScript(sid, workspace, buildStatScript(target), 30_000);
			if (!res?.ok && (res?.code === "not_found" || res?.code === "missing")) {
				const lookup = await lookupSuffixInWorkspace(sid, workspace, path);
				const resolved = await resolveWithSuffixFallback(sid, workspace, path, lookup);
				if (resolved) {
					target = resolved;
					res = await runScript(sid, workspace, buildStatScript(target), 30_000);
				}
			}
			if (!res?.ok) return undefined;
			const size = Number(res.size) || 0;
			const mtime = Number(res.mtime) || 0;
			return {
				absolutePath: String(res.absolutePath || target),
				version: `${mtime}-${size}`,
				bytes: size,
			};
		},

		async list(workspaceFileScope, path, signal) {
			const sid = String(workspaceFileScope?.sessionId ?? "");
			const workspace = await resolveWorkspaceTarget(sid);
			if (!workspace) return base.list(workspaceFileScope, path, signal);
			const target = mapTargetPath(workspaceFileScope, path, workspace);
			const relative = computeListRelativePath({
				requestedPath: path,
				workspaceRoot: workspaceFileScope?.workspaceRoot ?? "",
				targetRoot: workspace.root,
			});
			const res = await runScript(sid, workspace, buildListScript(target, maxEntries), 60_000);
			if (!res?.ok) throwForScriptError(res, target, workspace, maxEntries);
			const entries = Array.isArray(res.entries) ? res.entries : [];
			return {
				path: relative,
				entries,
				truncated: Boolean(res.truncated),
			};
		},
	};

	/* 只覆盖方法，保留 typert 绑定、lookups 与 changes 流。 */
	service.read = (...args) => overrides.read(...args);
	service.readBytes = (...args) => overrides.readBytes(...args);
	service.readAll = (...args) => overrides.readAll(...args);
	service.readRelated = (...args) => overrides.readRelated(...args);
	service.stat = (...args) => overrides.stat(...args);
	service.list = (...args) => overrides.list(...args);
}
