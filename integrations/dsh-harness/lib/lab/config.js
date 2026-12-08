/**
 * lab 侧的运行配置：全部走环境变量 + ~/.dsh 轻量状态文件，默认值对准生产（服务器上的 daemon）。
 *
 * 关键变量：
 *   LAB_MBOT_SOCK         daemon unix socket 路径
 *   LAB_MBOT_WORKSPACE    可选全局默认 `机器:路径`；留空=每个新 Thread 默认使用 Principal 本机工作区
 *   LAB_MBOT_EXTERNAL_ID  可选固定 DSH external_id；留空则先读 ~/.dsh/lab-mbot-auth.json，再回退同 UID 本机 Principal
 *   LAB_MBOT_OWNER        client_id 前缀，默认 dsh
 *   LAB_MBOT_MODE         `canned` = 不连 daemon，用假事件（离线跑 UI）
 *   LAB_MBOT_STALL_S      等模型多久没有任何事件算卡死，默认 600（实测有 307s 的合法步骤）
 *   LAB_MBOT_TOOL_TIMEOUT_S  工具执行期的容忍度，默认 1800
 *   LAB_MBOT_TURN_CAP_S   单回合硬上限，默认 1800
 *   LAB_MBOT_VERBOSE=1    把事件流打到 stderr
 */
import { createHash, randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

/**
 * macchiatoBot 的 checkout 目录，用来定位 unix socket 和默认配置目录。
 * 优先级：LAB_MBOT_ROOT → MACCHIATO_HOME → $HOME/macchiatoBot
 */
function defaultRoot() {
	if (process.env.LAB_MBOT_ROOT) return process.env.LAB_MBOT_ROOT;
	if (process.env.MACCHIATO_HOME) return process.env.MACCHIATO_HOME;
	return join(homedir(), "macchiatoBot");
}

const DEFAULT_ROOT = defaultRoot();

function dshHomeDir() {
	return process.env.DSH_HOME || join(homedir(), ".dsh");
}

export function dshAuthStatePath() {
	return join(dshHomeDir(), "lab-mbot-auth.json");
}

export function dshThreadMapPath() {
	return join(dshHomeDir(), "lab-mbot-threads.json");
}

function readJsonSafe(path, fallback) {
	try {
		const parsed = JSON.parse(readFileSync(path, "utf8"));
		return parsed && typeof parsed === "object" ? parsed : fallback;
	} catch {
		return fallback;
	}
}

function writeJsonSafe(path, value) {
	try {
		mkdirSync(dirname(path), { recursive: true });
		writeFileSync(path, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 });
		return true;
	} catch {
		return false;
	}
}

/** 读取通过 `/login <绑定码>` 持久化的 DSH Principal 登录身份。 */
export function readDshPrincipalState() {
	const data = readJsonSafe(dshAuthStatePath(), null);
	if (!data || typeof data.externalId !== "string" || !data.externalId.trim()) return null;
	return {
		externalId: data.externalId.trim(),
		principalId: typeof data.principalId === "string" ? data.principalId : "",
		updatedAt: typeof data.updatedAt === "string" ? data.updatedAt : "",
	};
}

export function writeDshPrincipalState({ externalId, principalId = "" }) {
	const clean = String(externalId ?? "").trim();
	if (!clean) return false;
	return writeJsonSafe(dshAuthStatePath(), {
		externalId: clean,
		principalId: String(principalId ?? "").trim(),
		updatedAt: new Date().toISOString(),
	});
}

export function clearDshPrincipalState() {
	try {
		rmSync(dshAuthStatePath(), { force: true });
		return true;
	} catch {
		return false;
	}
}

export function generateDshExternalId(label = "") {
	const slug = String(label ?? "")
		.trim()
		.replace(/[^a-zA-Z0-9_-]+/g, "-")
		.replace(/^-+|-+$/g, "")
		.slice(0, 24);
	const rand = randomBytes(6).toString("hex");
	return slug ? `dsh:${slug}:${rand}` : `dsh:${rand}`;
}

/** 读取/保存 DSH sessionId ↔ mbot thread_id 的显式映射（多 Thread 与跨端接力共用）。 */
export function readPinnedThreadMap() {
	const raw = readJsonSafe(dshThreadMapPath(), {});
	const normalized = {};
	for (const [key, entry] of Object.entries(raw)) {
		if (!key) continue;
		if (typeof entry === "string" && entry.trim()) {
			normalized[key] = { threadId: entry.trim() };
		} else if (entry && typeof entry === "object" && typeof entry.threadId === "string" && entry.threadId.trim()) {
			normalized[key] = { ...entry, threadId: entry.threadId.trim() };
		}
	}
	return normalized;
}

export function getPinnedThreadEntry(dshSessionId) {
	const key = String(dshSessionId ?? "").trim();
	if (!key) return null;
	const map = readPinnedThreadMap();
	return map[key] ?? null;
}

export function getPinnedThread(dshSessionId) {
	return getPinnedThreadEntry(dshSessionId)?.threadId ?? "";
}

const PINNED_THREAD_LISTENERS = new Set();

/** 监听 DSH session ↔ Thread 绑定变更（首次建链、切换或清除），用于同步失效工作区缓存。 */
export function onPinnedThreadChange(listener) {
	if (typeof listener !== "function") return () => {};
	PINNED_THREAD_LISTENERS.add(listener);
	return () => {
		PINNED_THREAD_LISTENERS.delete(listener);
	};
}

function notifyPinnedThreadChange(dshSessionId, threadId) {
	for (const listener of Array.from(PINNED_THREAD_LISTENERS)) {
		try {
			listener(dshSessionId, threadId);
		} catch {
			/* ignore listener errors */
		}
	}
}

export function setPinnedThread(dshSessionId, threadId, extra = {}) {
	const key = String(dshSessionId ?? "").trim();
	const tid = String(threadId ?? "").trim();
	if (!key || !tid) return false;
	const map = readPinnedThreadMap();
	const prev = map[key];
	const changed = (prev?.threadId ?? "") !== tid;
	/* 同一 Thread 复用时保留既有同步游标与标题缓存；切换到了新 Thread 时重置旧游标 */
	const preserved = prev && prev.threadId === tid ? prev : {};
	map[key] = {
		...preserved,
		...extra,
		threadId: tid,
		updatedAt: new Date().toISOString(),
	};
	const ok = writeJsonSafe(dshThreadMapPath(), map);
	if (ok && changed) notifyPinnedThreadChange(key, tid);
	return ok;
}

export function updatePinnedThreadMeta(dshSessionId, patch = {}) {
	const key = String(dshSessionId ?? "").trim();
	if (!key) return false;
	const map = readPinnedThreadMap();
	const prev = map[key];
	if (!prev?.threadId) return false;
	map[key] = {
		...prev,
		...patch,
		threadId: prev.threadId,
		updatedAt: new Date().toISOString(),
	};
	return writeJsonSafe(dshThreadMapPath(), map);
}

export function clearPinnedThread(dshSessionId) {
	const key = String(dshSessionId ?? "").trim();
	if (!key) return true;
	const map = readJsonSafe(dshThreadMapPath(), {});
	if (!(key in map)) return true;
	delete map[key];
	const ok = writeJsonSafe(dshThreadMapPath(), map);
	if (ok) notifyPinnedThreadChange(key, "");
	return ok;
}

function readDshChannelToken(rootDir) {
	const env = process.env;
	const explicit = (env.LAB_MBOT_CHANNEL_TOKEN || env.MACCHIATO_DSH_IPC_TOKEN || "").trim();
	if (explicit) return explicit;
	const candidates = [];
	if (env.MACCHIATO_AUTH_DB) {
		candidates.push(join(dirname(env.MACCHIATO_AUTH_DB), ".dsh_ipc.token"));
	}
	candidates.push(join(rootDir, "data/auth/.dsh_ipc.token"));
	for (const path of candidates) {
		try {
			const val = readFileSync(path, "utf8").trim();
			if (val) return val;
		} catch {
			/* ignore */
		}
	}
	return null;
}

/** `机器:路径` → `{login, path}`；没有冒号则视为本机路径。 */
export function parseWorkspace(raw) {
	const text = String(raw ?? "").trim();
	if (!text) return null;
	const cut = text.indexOf(":");
	if (cut < 0) return { login: "", path: text };
	return { login: text.slice(0, cut).trim(), path: text.slice(cut + 1).trim() };
}

export function labConfig() {
	const env = process.env;
	const rootDir = env.MB_ROOT || DEFAULT_ROOT;
	const savedAuth = readDshPrincipalState();
	const externalId = (env.LAB_MBOT_EXTERNAL_ID || savedAuth?.externalId || "").trim();
	return {
		socket: env.LAB_MBOT_SOCK || join(rootDir, "data/automation/automation.sock"),
		channelToken: readDshChannelToken(rootDir),
		hostId: (env.MACCHIATO_HOST_ID || "local").trim() || "local",
		externalId,
		workspace: parseWorkspace(env.LAB_MBOT_WORKSPACE),
		owner: env.LAB_MBOT_OWNER || "dsh",
		canned: env.LAB_MBOT_MODE === "canned",
		verbose: env.LAB_MBOT_VERBOSE === "1",
		stallMs: Math.max(30, Number(env.LAB_MBOT_STALL_S || 600)) * 1000,
		toolMs: Math.max(30, Number(env.LAB_MBOT_TOOL_TIMEOUT_S || 1800)) * 1000,
		turnCapMs: Math.max(30, Number(env.LAB_MBOT_TURN_CAP_S || 1800)) * 1000,
	};
}

/**
 * DSH 会话 ↔ mbot Principal/Thread 的稳定映射。
 *
 * 每个 DSH 会话默认对应 Principal 下的一个独立 Thread（也可通过 `/thread use <id>` 切换到已有 Thread）。
 */
export function mbotIdentity(dshSessionId, cfg) {
	const digest = createHash("sha1").update(String(dshSessionId)).digest("hex").slice(0, 12);
	const pinned = getPinnedThread(dshSessionId);
	return {
		dshSessionId: String(dshSessionId ?? ""),
		clientId: `${cfg.owner}:${dshSessionId}`,
		sessionId: `dsh-${digest}`,
		threadTitle: `dsh-${digest}`,
		pinnedThreadId: pinned,
	};
}
