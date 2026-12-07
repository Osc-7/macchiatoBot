/**
 * Unified chronological Thread sync + dynamic `@<machine>` badge + manual rename lock bridge.
 *
 * Responsibilities:
 *   1. Daemon `ThreadStore` is the single source of truth for the active Principal's chat Threads.
 *      Every active `chat` Thread (Feishu, CLI, legacy `主对话`, DSH web) is mirrored into DSH's
 *      single flat default workspace (`/home/ubuntu`) preserving real historical timestamps so
 *      the sidebar sorts purely by `updated_at` descending with zero frontend grouping/prefixes.
 *   2. Incremental message mirroring (`thread_history` with `after_seq`) pulls newly committed
 *      cross-channel messages into existing DSH sessions without duplicating DSH-initiated turns.
 *   3. Clean Thread titles + live remote workspace metadata: DSH `session/title` always holds the
 *      clean base title (no trailing `@<login>` baked into text); `lastRemoteLogin` / `lastRemotePath`
 *      are synced into `lab-mbot-threads.json` so the frontend renders crisp workspace tags in the
 *      sidebar and conversation header without truncating machine names.
 *   4. Manual rename interception: wraps `ctx.sessionTitle.rename` so renaming in the DSH sidebar
 *      strips any legacy trailing ` @<login>` suffix, calls daemon `thread_rename` (which sets
 *      `meta.title_locked = true`), and keeps the clean title locally without echo loops.
 */
import { randomUUID } from "node:crypto";
import { homedir } from "node:os";
import { filterAlreadyMirroredTail } from "./lab/cancel.js";
import {
	clearPinnedThread,
	getPinnedThreadEntry,
	labConfig,
	readPinnedThreadMap,
	setPinnedThread,
	updatePinnedThreadMeta,
} from "./lab/config.js";
import {
	isDshTurnActive,
	registerThreadSyncHandler,
	withSuppressedDaemonArchive,
} from "./lab/sync-bus.js";
import {
	buildMirrorTurnEvents,
	dshPresetToMode,
	extractRemoteLogin,
	extractRemotePath,
	isPlaceholderTitle,
	maxTurnNumberInEvents,
	modeToDshPreset,
	parseDaemonTimestampMs,
	stripDisplayBadge,
} from "./lab/title-format.js";
import { MbotLink, authenticateDsh } from "./lab/wire.js";

export const name = "lab-mbot-thread-sync";
export const inject = [
	"workspaceRegistry",
	"sessions",
	"sessionPersistence",
	"sessionTitle",
	"permissionPresets",
	"agents",
	"sessionController",
];

const INITIAL_HISTORY_LIMIT = 60;
const INCREMENTAL_HISTORY_LIMIT = 100;
const DEFAULT_POLL_INTERVAL_MS = 8_000;
const STARTUP_DELAY_MS = 1_500;
const MANUAL_RENAME_GRACE_MS = 12_000;
const RECENT_LOGIN_TTL_MS = 5 * 60_000;
const STALE_BLANK_IDLE_MS = 30 * 60_000;

function readPollIntervalMs() {
	const raw = Number(process.env.LAB_MBOT_SYNC_INTERVAL_MS || DEFAULT_POLL_INTERVAL_MS);
	if (!Number.isFinite(raw) || raw <= 0) return DEFAULT_POLL_INTERVAL_MS;
	return Math.max(2_000, Math.min(120_000, Math.floor(raw)));
}

function readEventsSlice(slice) {
	if (Array.isArray(slice)) return slice;
	if (Array.isArray(slice?.events)) return slice.events;
	return [];
}

/**
 * Pure rename helper exported for unit tests: given raw user input in DSH UI and
 * current/recent remote badge metadata, compute clean daemon title + local display title.
 */
export function resolveManualRename(rawTitle, entry, nowMs = Date.now()) {
	const activeLogin = String(entry?.lastRemoteLogin ?? "").trim();
	const recentLogin =
		entry?.recentRemoteLogin &&
		Number.isFinite(Number(entry?.recentRemoteAt)) &&
		nowMs - Number(entry.recentRemoteAt) <= RECENT_LOGIN_TTL_MS
			? String(entry.recentRemoteLogin).trim()
			: "";
	const known = [];
	if (activeLogin) known.push(activeLogin);
	if (recentLogin && recentLogin !== activeLogin) known.push(recentLogin);
	const cleanTitle = stripDisplayBadge(rawTitle, known) || String(rawTitle ?? "").trim();
	return { cleanTitle, displayTitle: cleanTitle, activeLogin };
}

/**
 * Choose the clean DSH display title for an existing mirrored session without flashing
 * ugly `dsh-<hex>` placeholders during the brief window before daemon auto-naming finishes.
 * Strips any legacy trailing ` @<login>` suffix so remote workspace renders purely as a UI tag.
 */
export function chooseSyncedDisplayTitle({
	daemonBaseTitle,
	remoteLogin,
	currentDshTitle = "",
	knownLogins = [],
}) {
	const logins = [...(Array.isArray(knownLogins) ? knownLogins : []), remoteLogin];
	const cleanDaemon = stripDisplayBadge(daemonBaseTitle, logins);
	const cleanCurrentBase = stripDisplayBadge(currentDshTitle, logins);
	return isPlaceholderTitle(cleanDaemon) && cleanCurrentBase && !isPlaceholderTitle(cleanCurrentBase)
		? cleanCurrentBase
		: cleanDaemon;
}

/**
 * Pure blank-draft pruning selector exported for unit tests:
 * identifies unmapped, untitled, 0-turn DSH blank sessions safe to archive locally
 * without touching daemon Threads:
 *   - Pre-boot drafts (`createdAtMs < bootStartedAt`): archive on startup.
 *   - Multiple post-boot drafts: keep only the single newest one, archive older duplicates.
 *   - Single post-boot draft: archive once detached (`!isLive`) and idle >= `idleGraceMs`.
 */
export function selectStaleBlankSessions({
	candidates,
	nowMs = Date.now(),
	bootStartedAt = nowMs,
	idleGraceMs = STALE_BLANK_IDLE_MS,
}) {
	const list = Array.isArray(candidates) ? candidates : [];
	const toArchive = [];
	const postBoot = [];
	for (const item of list) {
		if (!item || !item.sessionId) continue;
		if (
			item.isArchived ||
			item.isPinned ||
			item.isRunning ||
			item.isSubagent ||
			item.hasParent ||
			item.hasTurn ||
			item.hasExplicitTitle
		) {
			continue;
		}
		const createdAt = Number(item.createdAtMs ?? 0) || 0;
		const lastEvent = Number(item.lastEventMs ?? 0) || 0;
		if (createdAt > 0 && createdAt < bootStartedAt) {
			toArchive.push(item.sessionId);
			continue;
		}
		postBoot.push({
			sessionId: item.sessionId,
			createdAt,
			lastActivity: Math.max(createdAt, lastEvent),
			isLive: Boolean(item.isLive),
		});
	}
	if (postBoot.length > 0) {
		postBoot.sort((a, b) => {
			if (b.createdAt !== a.createdAt) return b.createdAt - a.createdAt;
			return a.sessionId < b.sessionId ? -1 : 1;
		});
		const [newest, ...older] = postBoot;
		for (const dup of older) toArchive.push(dup.sessionId);
		if (!newest.isLive && newest.lastActivity > 0 && nowMs - newest.lastActivity >= idleGraceMs) {
			toArchive.push(newest.sessionId);
		}
	}
	return toArchive;
}

async function readSessionSummaryCold(sessionPersistence, sessionId) {
	let handle;
	try {
		handle = await sessionPersistence.open(sessionId, "read");
		const tail = [];
		let cursor = 0;
		let hasTurn = false;
		let lastTitle = "";
		let maxTurn = 0;
		let lastTime = 0;
		while (true) {
			const slice = await handle.read(cursor, 256);
			const events = readEventsSlice(slice);
			if (events.length === 0) break;
			for (const ev of events) {
				if (ev?.type === "turn/start" || ev?.type === "user/message") hasTurn = true;
				if (ev?.type === "session/title" && typeof ev?.data?.title === "string") {
					lastTitle = ev.data.title;
				}
				const t = Number(ev?.data?.turn ?? 0);
				if (Number.isFinite(t) && t > maxTurn) maxTurn = Math.floor(t);
				const tm = Number(ev?.time ?? 0);
				if (Number.isFinite(tm) && tm > lastTime) lastTime = Math.floor(tm);
			}
			cursor += events.length;
			if (events.length < 256) break;
		}
		void tail;
		return { cursor, hasTurn, lastTitle, maxTurn, lastTime };
	} catch {
		return null;
	} finally {
		await handle?.close?.().catch?.(() => {});
	}
}

async function pushManualRenameToDaemon({ threadId, cleanTitle, dshSessionId, logger }) {
	const config = labConfig();
	if (config.canned || !threadId || !cleanTitle) return false;
	const clientId = `${config.owner || "dsh"}:rename:${dshSessionId || "ui"}`;
	let link;
	try {
		link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
		await authenticateDsh(link, {
			clientId,
			config,
			ensureThread: false,
			timeoutMs: 10_000,
		});
		await link.request(
			"thread_rename",
			{ client_id: clientId, thread_id: threadId, title: cleanTitle },
			{ timeoutMs: 10_000 },
		);
		return true;
	} catch (error) {
		logger?.warn?.(
			`lab-mbot-thread-sync: 同步手动重命名到 daemon 失败 (${threadId}): ${String(error?.message || error)}`,
		);
		return false;
	} finally {
		link?.close();
	}
}

async function pushPermissionModeToDaemon({ threadId, mode, dshSessionId, logger }) {
	const config = labConfig();
	if (config.canned || !threadId || !mode) return false;
	const clientId = `${config.owner || "dsh"}:perm:${dshSessionId || "ui"}`;
	let link;
	try {
		link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
		await authenticateDsh(link, {
			clientId,
			config,
			ensureThread: false,
			timeoutMs: 10_000,
		});
		await link.request(
			"thread_switch",
			{ client_id: clientId, thread_id: threadId },
			{ timeoutMs: 10_000 },
		);
		if (mode === "yolo") {
			await link.request(
				"session_set_dangerous_mode",
				{ client_id: clientId, enabled: true },
				{ timeoutMs: 10_000 },
			);
			return true;
		}
		try {
			await link.request(
				"session_set_dangerous_mode",
				{ client_id: clientId, enabled: false },
				{ timeoutMs: 10_000 },
			);
		} catch {
			/* 非管理员用户无法调用 dangerous_mode 开关，继续设置审查模式 */
		}
		await link.request(
			"session_set_review_mode",
			{ client_id: clientId, mode: mode === "auto" ? "auto_review" : "user" },
			{ timeoutMs: 10_000 },
		);
		return true;
	} catch (error) {
		logger?.warn?.(
			`lab-mbot-thread-sync: 同步审批模式 (${mode}) 到 daemon 失败 (${threadId}): ${String(error?.message || error)}`,
		);
		return false;
	} finally {
		link?.close();
	}
}

export function apply(ctx) {
	const bootStartedAt = Date.now();
	const titles = ctx.sessionTitle;
	const origRename = titles.rename.bind(titles);
	const permService = ctx.get?.("permissionPresets") ?? ctx.permissionPresets ?? null;
	const origPermApply = typeof permService?.apply === "function" ? permService.apply.bind(permService) : null;
	/** sessionId → { cleanTitle, until } grace guard while `thread_rename` is committing. */
	const pendingManualRenames = new Map();
	/** sessionId → { mode, until } grace guard while `/permission` is committing. */
	const pendingManualModes = new Map();
	let disposed = false;
	let running = false;
	let queued = false;
	let queuedTitleOnly = true;

	/* 1. Intercept manual renames from DSH sidebar ("重命名会话"). */
	const wrappedRename = (session, rawTitle) => {
		const sid = String(session?.id ?? "").trim();
		const entry = sid ? getPinnedThreadEntry(sid) : null;
		if (!entry?.threadId) {
			return origRename(session, rawTitle);
		}
		const { cleanTitle, displayTitle, activeLogin } = resolveManualRename(rawTitle, entry);
		if (!cleanTitle) {
			return origRename(session, rawTitle);
		}
		const snapshot = origRename(session, displayTitle || cleanTitle);
		pendingManualRenames.set(sid, {
			cleanTitle,
			until: Date.now() + MANUAL_RENAME_GRACE_MS,
		});
		updatePinnedThreadMeta(sid, {
			lastBaseTitle: cleanTitle,
			lastDisplayTitle: snapshot.title,
			lastRemoteLogin: activeLogin,
		});
		void pushManualRenameToDaemon({
			threadId: entry.threadId,
			cleanTitle,
			dshSessionId: sid,
			logger: ctx.logger,
		});
		return snapshot;
	};

	ctx.effect(() => {
		titles.rename = wrappedRename;
		return () => {
			titles.rename = origRename;
		};
	}, "lab-mbot-thread-sync: 拦截手动重命名并锁定 daemon 标题");

	/* 1b. Intercept composer /permission preset switches → persist ask/auto/yolo to daemon. */
	if (permService && origPermApply) {
		const wrappedPermApply = (session, presetName, setApproval) => {
			const res = origPermApply(session, presetName, setApproval);
			const sid = String(session?.id ?? "").trim();
			const mode = dshPresetToMode(presetName);
			const entry = sid && mode ? getPinnedThreadEntry(sid) : null;
			if (entry?.threadId && mode) {
				pendingManualModes.set(sid, { mode, until: Date.now() + MANUAL_RENAME_GRACE_MS });
				updatePinnedThreadMeta(sid, { lastEffectiveMode: mode });
				void pushPermissionModeToDaemon({
					threadId: entry.threadId,
					mode,
					dshSessionId: sid,
					logger: ctx.logger,
				}).then((ok) => {
					if (!ok) pendingManualModes.delete(sid);
				});
			}
			return res;
		};
		ctx.effect(() => {
			permService.apply = wrappedPermApply;
			return () => {
				permService.apply = origPermApply;
			};
		}, "lab-mbot-thread-sync: 同步底部审批模式到 daemon");
	}

	function applyDaemonModeLocally(session, mode) {
		if (!permService || !origPermApply || !session) return false;
		const desiredPreset = modeToDshPreset(mode);
		if (!desiredPreset) return false;
		try {
			if (permService.current(session) === desiredPreset) return true;
			const agent = ctx.agents.get(session.id);
			origPermApply(session, desiredPreset, (policy) => {
				if (agent && typeof ctx.approval?.setPolicy === "function") {
					ctx.approval.setPolicy(agent, policy);
				} else {
					session.append("approval/policy", { policy });
				}
			});
			return true;
		} catch (error) {
			ctx.logger?.debug?.(
				`lab-mbot-thread-sync: 同步会话 ${session.id} 审批模式 → ${desiredPreset} 跳过：${String(error?.message || error)}`,
			);
			return false;
		}
	}

	async function ensureLiveSession(sessionId) {
		const existing = ctx.sessions.get(sessionId);
		if (existing) return existing;
		const resolved = await ctx.sessionController.resolveAgent(sessionId);
		return resolved?.session ?? ctx.sessions.get(sessionId) ?? null;
	}

	async function createMirroredSession({ link, clientId, ownerRef, workspace, thread }) {
		const tid = String(thread.thread_id || "").trim();
		if (!tid) return null;
		const headSeq = Math.max(0, Number(thread.head_seq ?? 0) || 0);
		const baseTitle = String(thread.title ?? "").trim() || tid;
		const remoteLogin = extractRemoteLogin(thread.remote_workspace);
		const remotePath = extractRemotePath(thread.remote_workspace);
		const desiredDisplay = stripDisplayBadge(baseTitle, remoteLogin ? [remoteLogin] : []) || baseTitle;
		const threadUpdatedMs = parseDaemonTimestampMs(thread.updated_at, Date.now());
		const threadCreatedMs = parseDaemonTimestampMs(thread.created_at, threadUpdatedMs);

		let messages = [];
		if (headSeq > 0) {
			try {
				const hist = await link.request(
					"thread_history",
					{ client_id: clientId, thread_id: tid, limit: INITIAL_HISTORY_LIMIT },
					{ timeoutMs: 15_000 },
				);
				if (Array.isArray(hist?.messages)) messages = hist.messages;
			} catch (error) {
				ctx.logger?.warn?.(
					`lab-mbot-thread-sync: 拉取 Thread ${tid} 历史失败：${String(error?.message || error)}`,
				);
			}
		}

		const mirrorEvents = buildMirrorTurnEvents(messages, {
			startSeq: 0,
			startTurn: 1,
			defaultTimeMs: threadUpdatedMs,
		});
		const hasUserPrompt = mirrorEvents.some(
			(ev) => ev.type === "user/message" && ev.data?.source?.kind === "user",
		);
		const firstEventTime = mirrorEvents.length > 0 ? mirrorEvents[0].time : threadUpdatedMs;
		const lastEventTime = mirrorEvents.length > 0 ? mirrorEvents[mirrorEvents.length - 1].time : threadUpdatedMs;
		/* DSH computes `updatedAt = Math.max(header.createdAt, lastPromptAt)`.
		 * When user prompts exist, keep `createdAt <= firstEventTime` so `updatedAt` equals
		 * the real last prompt time; when absent, set `createdAt = threadUpdatedMs`. */
		const headerCreatedAt = hasUserPrompt
			? Math.min(threadCreatedMs, firstEventTime)
			: threadUpdatedMs;

		const allEvents = [
			...mirrorEvents,
			{
				type: "session/title",
				seq: mirrorEvents.length,
				time: Math.max(headerCreatedAt, lastEventTime),
				data: {
					title: desiredDisplay,
					messageSeqs: [],
					source: { kind: "user" },
				},
			},
		];

		const sessionId = `session-${randomUUID()}`;
		const handle = await ctx.sessionPersistence.create({
			version: 3,
			id: sessionId,
			createdAt: headerCreatedAt,
			cwd: workspace.path,
			isSeeded: false,
			delegationDepth: 0,
			agentPreset: "mbot",
		});
		try {
			await handle.append(allEvents);
			await handle.flush();
		} finally {
			await handle.close();
		}
		await workspace.attachSession(sessionId);
		const effectiveMode = dshPresetToMode(modeToDshPreset(thread.effective_mode)) || "ask";
		setPinnedThread(sessionId, tid, {
			ownerRef,
			lastSyncedSeq: headSeq,
			lastBaseTitle: baseTitle,
			lastDisplayTitle: desiredDisplay,
			lastRemoteLogin: remoteLogin,
			lastRemotePath: remotePath,
			isMain: Boolean(thread.is_main),
			lastEffectiveMode: effectiveMode,
			...(remoteLogin ? { recentRemoteLogin: remoteLogin, recentRemoteAt: Date.now() } : {}),
		});
		try {
			const liveSession = await ensureLiveSession(sessionId);
			if (liveSession) applyDaemonModeLocally(liveSession, effectiveMode);
		} catch (error) {
			ctx.logger?.warn?.(
				`lab-mbot-thread-sync: 激活镜像会话 ${sessionId} (${tid}) 失败：${String(error?.message || error)}`,
			);
		}
		return sessionId;
	}

	async function appendCrossChannelMessages({ sessionId, messages, threadUpdatedMs }) {
		if (!Array.isArray(messages) || messages.length === 0) return false;
		const live = ctx.sessions.get(sessionId);
		if (live) {
			const existingEvents = live.snapshotEvents();
			const deduped = filterAlreadyMirroredTail(messages, existingEvents);
			if (deduped.length === 0) return false;
			const startTurn = maxTurnNumberInEvents(existingEvents) + 1;
			const built = buildMirrorTurnEvents(deduped, {
				startSeq: existingEvents.length,
				startTurn,
				defaultTimeMs: threadUpdatedMs,
			});
			if (built.length === 0) return false;
			for (const ev of built) {
				const opts = ev.surfaceOp ? { surfaceOp: ev.surfaceOp } : undefined;
				if (opts) live.append(ev.type, ev.data, opts);
				else live.append(ev.type, ev.data);
			}
			return true;
		}
		/* Cold session: write with exact historical daemon timestamps before resuming. */
		const cold = await readSessionSummaryCold(ctx.sessionPersistence, sessionId);
		if (!cold) return false;
		const built = buildMirrorTurnEvents(messages, {
			startSeq: cold.cursor,
			startTurn: cold.maxTurn + 1,
			defaultTimeMs: threadUpdatedMs,
			minTimeMs: cold.lastTime,
		});
		if (built.length === 0) return false;
		const handle = await ctx.sessionPersistence.open(sessionId, "write");
		try {
			await handle.append(built);
			await handle.flush();
		} finally {
			await handle.close();
		}
		await ensureLiveSession(sessionId).catch(() => {});
		return true;
	}

	async function reconcileExistingSession({ link, clientId, ownerRef, sessionId, entry, thread, titleOnly }) {
		const tid = String(thread.thread_id || "").trim();
		const headSeq = Math.max(0, Number(thread.head_seq ?? 0) || 0);
		const daemonBaseTitle = String(thread.title ?? "").trim() || tid;
		const remoteLogin = extractRemoteLogin(thread.remote_workspace);
		const remotePath = extractRemotePath(thread.remote_workspace);
		const threadUpdatedMs = parseDaemonTimestampMs(thread.updated_at, Date.now());
		const turnRunning = isDshTurnActive(sessionId) || ctx.agents.get(sessionId)?.status === "running";

		const metaPatch = {};
		if (entry.ownerRef !== ownerRef) metaPatch.ownerRef = ownerRef;

		let lastSyncedSeq = typeof entry.lastSyncedSeq === "number" ? entry.lastSyncedSeq : null;
		let coldSummary = null;
		const live = ctx.sessions.get(sessionId);

		/* First-time upgrade migration: avoid replaying history already stored natively by DSH. */
		if (lastSyncedSeq === null) {
			let alreadyHasTurns = false;
			if (live) {
				alreadyHasTurns = live
					.snapshotEvents()
					.some((ev) => ev?.type === "turn/start" || ev?.type === "user/message");
			} else {
				coldSummary = await readSessionSummaryCold(ctx.sessionPersistence, sessionId);
				alreadyHasTurns = Boolean(coldSummary?.hasTurn);
			}
			lastSyncedSeq = alreadyHasTurns ? headSeq : 0;
			metaPatch.lastSyncedSeq = lastSyncedSeq;
		}

		/* Incremental cross-channel messages (never while DSH itself is executing a turn). */
		if (!titleOnly && !turnRunning && headSeq > lastSyncedSeq) {
			try {
				const hist = await link.request(
					"thread_history",
					{
						client_id: clientId,
						thread_id: tid,
						after_seq: lastSyncedSeq,
						limit: INCREMENTAL_HISTORY_LIMIT,
					},
					{ timeoutMs: 15_000 },
				);
				const rows = (Array.isArray(hist?.messages) ? hist.messages : []).filter(
					(m) => Number(m?.seq ?? 0) > lastSyncedSeq,
				);
				if (rows.length > 0) {
					await appendCrossChannelMessages({
						sessionId,
						messages: rows,
						threadUpdatedMs,
					});
				}
				lastSyncedSeq = headSeq;
				metaPatch.lastSyncedSeq = headSeq;
			} catch (error) {
				ctx.logger?.debug?.(
					`lab-mbot-thread-sync: 增量同步 Thread ${tid} 消息失败：${String(error?.message || error)}`,
				);
			}
		}

		/* Grace window while an in-flight manual rename commits to daemon. */
		let effectiveDaemonBase = daemonBaseTitle;
		const pending = pendingManualRenames.get(sessionId);
		if (pending) {
			if (daemonBaseTitle === pending.cleanTitle || Date.now() >= pending.until) {
				pendingManualRenames.delete(sessionId);
			} else {
				effectiveDaemonBase = pending.cleanTitle;
			}
		}

		const liveAfter = ctx.sessions.get(sessionId);
		let currentDshTitle = "";
		if (liveAfter) {
			currentDshTitle = titles.get(liveAfter)?.title ?? "";
		} else if (typeof entry.lastDisplayTitle === "string" && entry.lastDisplayTitle) {
			currentDshTitle = entry.lastDisplayTitle;
		} else {
			coldSummary ??= await readSessionSummaryCold(ctx.sessionPersistence, sessionId);
			currentDshTitle = coldSummary?.lastTitle ?? "";
		}

		const knownLogins = [entry.lastRemoteLogin, entry.recentRemoteLogin].filter(Boolean);
		const targetDisplay = chooseSyncedDisplayTitle({
			daemonBaseTitle: effectiveDaemonBase,
			remoteLogin,
			currentDshTitle,
			knownLogins,
		});

		if (targetDisplay && targetDisplay !== currentDshTitle) {
			try {
				const session = await ensureLiveSession(sessionId);
				if (session) {
					const actual = titles.get(session)?.title ?? "";
					if (actual !== targetDisplay) {
						origRename(session, targetDisplay);
					}
					metaPatch.lastDisplayTitle = targetDisplay;
				}
			} catch (error) {
				ctx.logger?.warn?.(
					`lab-mbot-thread-sync: 更新会话标题 ${sessionId} → ${JSON.stringify(targetDisplay)} 失败：${String(error?.message || error)}`,
				);
			}
		} else if (targetDisplay && entry.lastDisplayTitle !== targetDisplay) {
			metaPatch.lastDisplayTitle = targetDisplay;
		}

		if (entry.lastBaseTitle !== effectiveDaemonBase) {
			metaPatch.lastBaseTitle = effectiveDaemonBase;
		}
		const threadIsMain = Boolean(thread.is_main);
		if (Boolean(entry.isMain) !== threadIsMain) {
			metaPatch.isMain = threadIsMain;
		}
		const remoteChanged =
			(entry.lastRemoteLogin ?? "") !== remoteLogin || (entry.lastRemotePath ?? "") !== remotePath;
		if ((entry.lastRemoteLogin ?? "") !== remoteLogin) {
			metaPatch.lastRemoteLogin = remoteLogin;
		}
		if ((entry.lastRemotePath ?? "") !== remotePath) {
			metaPatch.lastRemotePath = remotePath;
		}
		if (remoteChanged) {
			/* 远程/本机工作区或根目录切换时立刻清掉 workspace-files 缓存与旧通道。 */
			void import("./workspace-files.js")
				.then((m) => m.invalidateRemoteWorkspaceCache?.(sessionId))
				.catch(() => {});
		}
		if (remoteLogin && entry.recentRemoteLogin !== remoteLogin) {
			metaPatch.recentRemoteLogin = remoteLogin;
			metaPatch.recentRemoteAt = Date.now();
		} else if (remoteLogin && !entry.recentRemoteAt) {
			metaPatch.recentRemoteAt = Date.now();
		}

		/* Sync daemon effective approval mode (ask/auto/yolo) → DSH bottom preset picker. */
		const daemonMode = dshPresetToMode(modeToDshPreset(thread.effective_mode));
		if (daemonMode && permService && origPermApply) {
			let targetMode = daemonMode;
			const pendingMode = pendingManualModes.get(sessionId);
			if (pendingMode) {
				if (daemonMode === pendingMode.mode || Date.now() >= pendingMode.until) {
					pendingManualModes.delete(sessionId);
				} else {
					targetMode = pendingMode.mode;
				}
			}
			const liveModeSession = ctx.sessions.get(sessionId);
			const currentPreset = liveModeSession ? permService.current(liveModeSession) : modeToDshPreset(entry.lastEffectiveMode);
			const desiredPreset = modeToDshPreset(targetMode);
			const needsModeSync =
				entry.lastEffectiveMode === undefined ||
				entry.lastEffectiveMode !== targetMode ||
				(liveModeSession && currentPreset !== desiredPreset);
			if (needsModeSync) {
				try {
					const session = await ensureLiveSession(sessionId);
					if (session && applyDaemonModeLocally(session, targetMode)) {
						metaPatch.lastEffectiveMode = targetMode;
					}
				} catch {
					/* ignore */
				}
			}
		}

		if (Object.keys(metaPatch).length > 0) {
			updatePinnedThreadMeta(sessionId, metaPatch);
		}
	}

	async function pruneStaleBlankSessions({ storedList, archivedSet }) {
		const freshPinned = readPinnedThreadMap();
		const headerById = new Map();
		for (const snap of Array.isArray(storedList) ? storedList : []) {
			const sid = String(snap?.header?.id ?? "").trim();
			if (sid) headerById.set(sid, snap.header);
		}
		for (const live of ctx.sessions.list()) {
			if (live?.id && !headerById.has(live.id)) headerById.set(live.id, live.header ?? {});
		}

		const candidates = [];
		for (const [sid, header] of headerById.entries()) {
			if (disposed) return;
			if (archivedSet.has(sid)) continue;
			if (Object.prototype.hasOwnProperty.call(freshPinned, sid)) continue;
			if (header?.origin === "subagent" || Boolean(header?.parentSessionId)) continue;
			if (isDshTurnActive(sid) || ctx.agents.get(sid)?.status === "running") continue;

			const live = ctx.sessions.get(sid);
			let hasTurn = false;
			let hasExplicitTitle = false;
			let lastEventMs = 0;
			if (live) {
				const events = live.snapshotEvents();
				hasTurn = events.some((ev) => ev?.type === "turn/start" || ev?.type === "user/message");
				hasExplicitTitle = Boolean(String(titles.get(live)?.title ?? "").trim());
				for (const ev of events) {
					const tm = Number(ev?.time ?? 0);
					if (Number.isFinite(tm) && tm > lastEventMs) lastEventMs = Math.floor(tm);
				}
			} else {
				const summary = await readSessionSummaryCold(ctx.sessionPersistence, sid);
				if (!summary) continue;
				hasTurn = Boolean(summary.hasTurn);
				hasExplicitTitle = Boolean(String(summary.lastTitle ?? "").trim());
				lastEventMs = Number(summary.lastTime ?? 0) || 0;
			}
			candidates.push({
				sessionId: sid,
				createdAtMs: Number(header?.createdAt ?? 0) || 0,
				lastEventMs,
				isArchived: false,
				isPinned: false,
				isRunning: false,
				isSubagent: false,
				hasParent: false,
				hasTurn,
				hasExplicitTitle,
				isLive: Boolean(live),
			});
		}

		const staleIds = selectStaleBlankSessions({
			candidates,
			nowMs: Date.now(),
			bootStartedAt,
			idleGraceMs: STALE_BLANK_IDLE_MS,
		});
		for (const sid of staleIds) {
			if (disposed || archivedSet.has(sid)) continue;
			await withSuppressedDaemonArchive(sid, () =>
				ctx.workspaceRegistry.archiveSession(sid).catch(() => {}),
			);
			archivedSet.add(sid);
			ctx.logger?.info?.(`lab-mbot-thread-sync: 已自动归档残留空白草稿会话 ${sid}`);
		}
	}

	async function syncOnce({ titleOnly = false } = {}) {
		if (disposed) return;
		const config = labConfig();
		if (config.canned) return;

		const clientId = `${config.owner || "dsh"}:sync`;
		let link;
		try {
			link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
			const auth = await authenticateDsh(link, {
				clientId,
				config,
				ensureThread: false,
				timeoutMs: 10_000,
			});
			const ownerRef = auth.ownerRef;
			if (!ownerRef) return;

			const listed = await link.request(
				"thread_list",
				{ client_id: clientId, limit: 100 },
				{ timeoutMs: 10_000 },
			);
			const threads = Array.isArray(listed?.threads) ? listed.threads : [];
			const activeThreadIds = new Set(threads.map((t) => String(t?.thread_id ?? "")).filter(Boolean));
			const workspace = await ctx.workspaceRegistry.create(homedir(), "默认");

			const archivedSet = new Set(ctx.workspaceRegistry.archivedSessionIds || []);
			const storedList = await ctx.sessionPersistence.list();
			const knownSessionIds = new Set(
				storedList.map((snap) => String(snap?.header?.id ?? "")).filter(Boolean),
			);
			for (const live of ctx.sessions.list()) knownSessionIds.add(live.id);

			const pinnedMap = readPinnedThreadMap();
			const threadToSessions = new Map();
			for (const [sid, entry] of Object.entries(pinnedMap)) {
				const tid = entry.threadId;
				const entryOwner = String(entry.ownerRef ?? "").trim();
				const exists = knownSessionIds.has(sid);
				if (!exists) {
					clearPinnedThread(sid);
					continue;
				}
				/* Principal switched: hide other Principal's mirrored rows locally without daemon archive. */
				if (entryOwner && entryOwner !== ownerRef) {
					if (!titleOnly && !archivedSet.has(sid)) {
						await withSuppressedDaemonArchive(sid, () =>
							ctx.workspaceRegistry.archiveSession(sid).catch(() => {}),
						);
						archivedSet.add(sid);
					}
					continue;
				}
				/* Thread archived from another frontend (Feishu / CLI): hide mirrored row locally. */
				if (!activeThreadIds.has(tid)) {
					if (!titleOnly && !archivedSet.has(sid)) {
						await withSuppressedDaemonArchive(sid, () =>
							ctx.workspaceRegistry.archiveSession(sid).catch(() => {}),
						);
						archivedSet.add(sid);
					}
					clearPinnedThread(sid);
					continue;
				}
				if (archivedSet.has(sid)) {
					/* Old mirror was locally archived (e.g. during Principal switch); drop stale pin so we re-mirror cleanly. */
					clearPinnedThread(sid);
					continue;
				}
				const bucket = threadToSessions.get(tid) ?? [];
				bucket.push({ sessionId: sid, entry });
				threadToSessions.set(tid, bucket);
			}

			for (const thread of threads) {
				if (disposed) return;
				const tid = String(thread?.thread_id ?? "").trim();
				if (!tid) continue;
				const mapped = threadToSessions.get(tid);
				if (!mapped || mapped.length === 0) {
					if (!titleOnly) {
						try {
							await createMirroredSession({
								link,
								clientId,
								ownerRef,
								workspace,
								thread,
							});
						} catch (error) {
							ctx.logger?.warn?.(
								`lab-mbot-thread-sync: 镜像 Thread ${tid} 失败：${String(error?.message || error)}`,
							);
						}
					}
					continue;
				}
				for (const item of mapped) {
					await reconcileExistingSession({
						link,
						clientId,
						ownerRef,
						sessionId: item.sessionId,
						entry: item.entry,
						thread,
						titleOnly,
					});
				}
			}

			/* Auto-archive stale 0-turn unmapped blank DSH drafts (prevents lingering `ubuntu` rows). */
			if (!titleOnly && !disposed) {
				await pruneStaleBlankSessions({ storedList, archivedSet });
			}
		} catch (error) {
			ctx.logger?.debug?.(
				`lab-mbot-thread-sync: 同步跳过：${String(error?.message || error)}`,
			);
		} finally {
			link?.close();
		}
	}

	async function requestSync({ titleOnly = false } = {}) {
		if (disposed) return;
		if (running) {
			queued = true;
			queuedTitleOnly = queuedTitleOnly && Boolean(titleOnly);
			return;
		}
		running = true;
		try {
			await syncOnce({ titleOnly: Boolean(titleOnly) });
		} finally {
			running = false;
			if (queued && !disposed) {
				const nextTitleOnly = queuedTitleOnly;
				queued = false;
				queuedTitleOnly = true;
				void requestSync({ titleOnly: nextTitleOnly });
			}
		}
	}

	ctx.effect(() => {
		const unregister = registerThreadSyncHandler(requestSync);
		const startupTimer = setTimeout(() => {
			void requestSync({ titleOnly: false });
		}, STARTUP_DELAY_MS);
		startupTimer.unref?.();

		const pollTimer = setInterval(() => {
			void requestSync({ titleOnly: false });
		}, readPollIntervalMs());
		pollTimer.unref?.();

		return () => {
			disposed = true;
			unregister();
			clearTimeout(startupTimer);
			clearInterval(pollTimer);
		};
	}, "lab-mbot-thread-sync: 周期与事件驱动同步 daemon Thread");
}
