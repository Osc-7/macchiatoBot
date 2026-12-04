/**
 * Lightweight zero-dependency in-process coordination bus between
 * `thread-sync.js`, `workspaces-sync.js`, `turn.js`, `step.js`, `commands.js`, and `web-auth.js`.
 */

let syncHandler = null;
const pendingTimers = new Set();
const activeTurns = new Map();
const suppressedDaemonArchives = new Set();

/** Register the active `thread-sync` trigger function. Returns an unregister disposer. */
export function registerThreadSyncHandler(fn) {
	syncHandler = typeof fn === "function" ? fn : null;
	return () => {
		if (syncHandler === fn) syncHandler = null;
		for (const timer of pendingTimers) clearTimeout(timer);
		pendingTimers.clear();
	};
}

/** Request an immediate or delayed DSH ↔ daemon Thread sync pass (no-op when unmounted). */
export function triggerThreadSync({ titleOnly = false, delayMs = 0 } = {}) {
	if (typeof syncHandler !== "function") return;
	const wait = Math.max(0, Number(delayMs) || 0);
	if (wait === 0) {
		try {
			void Promise.resolve(syncHandler({ titleOnly: Boolean(titleOnly) })).catch(() => {});
		} catch {
			/* ignore */
		}
		return;
	}
	const timer = setTimeout(() => {
		pendingTimers.delete(timer);
		if (typeof syncHandler !== "function") return;
		try {
			void Promise.resolve(syncHandler({ titleOnly: Boolean(titleOnly) })).catch(() => {});
		} catch {
			/* ignore */
		}
	}, wait);
	timer.unref?.();
	pendingTimers.add(timer);
}

/** Track sessions currently executing a DSH-initiated turn so incremental sync skips duplicate appends. */
export function markDshTurnActive(sessionId) {
	const sid = String(sessionId ?? "").trim();
	if (!sid) return;
	activeTurns.set(sid, (activeTurns.get(sid) || 0) + 1);
}

export function clearDshTurnActive(sessionId) {
	const sid = String(sessionId ?? "").trim();
	if (!sid) return;
	const next = (activeTurns.get(sid) || 0) - 1;
	if (next <= 0) activeTurns.delete(sid);
	else activeTurns.set(sid, next);
}

export function isDshTurnActive(sessionId) {
	const sid = String(sessionId ?? "").trim();
	return Boolean(sid && (activeTurns.get(sid) || 0) > 0);
}

/** Suppress echoing `thread_archive` back to daemon during internal sidebar reconciliation. */
export async function withSuppressedDaemonArchive(sessionId, fn) {
	const sid = String(sessionId ?? "").trim();
	if (!sid) return fn();
	suppressedDaemonArchives.add(sid);
	try {
		return await fn();
	} finally {
		suppressedDaemonArchives.delete(sid);
	}
}

export function isDaemonArchiveSuppressed(sessionId) {
	const sid = String(sessionId ?? "").trim();
	return Boolean(sid && suppressedDaemonArchives.has(sid));
}
