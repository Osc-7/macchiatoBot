/**
 * Pure display-title & mirror-event helpers for unified DSH ↔ daemon Thread sync.
 * Intentionally zero `@deepseek-ai/*` imports so Node unit tests run standalone.
 */
import { randomUUID } from "node:crypto";

const PLACEHOLDER_EXACT = new Set([
	"新会话",
	"新对话",
	"untitled",
	"new session",
	"new chat",
	"chat",
	"dsh",
	"web",
	"default",
]);
const DSH_AUTO_RE = /^dsh-[0-9a-f]{6,}$/i;
const ANY_BADGE_RE = /\s+@[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

function escapeRegex(value) {
	return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Extract clean remote machine login from daemon `remote_workspace` metadata, or `""` for local. */
export function extractRemoteLogin(remoteWorkspace) {
	if (!remoteWorkspace || typeof remoteWorkspace !== "object") return "";
	const login = typeof remoteWorkspace.login === "string" ? remoteWorkspace.login.trim() : "";
	return login;
}

/** Extract clean remote root path from daemon `remote_workspace` metadata, or `""`. */
export function extractRemotePath(remoteWorkspace) {
	if (!remoteWorkspace || typeof remoteWorkspace !== "object") return "";
	for (const key of ["resolved_path", "requested_path", "path"]) {
		const raw = remoteWorkspace[key];
		if (typeof raw === "string" && raw.trim()) return raw.trim();
	}
	return "";
}

/** Whether a Thread title is empty or an auto-generated placeholder (awaiting small-model naming). */
export function isPlaceholderTitle(title) {
	const clean = String(title ?? "").trim();
	if (!clean) return true;
	if (PLACEHOLDER_EXACT.has(clean.toLowerCase())) return true;
	return DSH_AUTO_RE.test(clean);
}

/**
 * Strip display-only trailing ` @<login>` suffix added for remote workspaces.
 * Never reduces a title to empty string (e.g. if user literally enters `@macbook`).
 */
export function stripDisplayBadge(rawTitle, knownLogins = [], { stripAny = false } = {}) {
	const clean = String(rawTitle ?? "").trim();
	if (!clean) return "";
	const candidates = Array.isArray(knownLogins) ? knownLogins : [knownLogins];
	for (const item of candidates) {
		const login = String(item ?? "").trim();
		if (!login) continue;
		const re = new RegExp(`\\s+@${escapeRegex(login)}$`);
		const stripped = clean.replace(re, "").trim();
		if (stripped) return stripped;
	}
	if (stripAny) {
		const stripped = clean.replace(ANY_BADGE_RE, "").trim();
		if (stripped) return stripped;
	}
	return clean;
}

/** Map daemon approval mode (`ask` / `auto` / `yolo`) ↔ DSH permission preset key. */
export function modeToDshPreset(mode) {
	const norm = String(mode ?? "").trim().toLowerCase();
	if (norm === "yolo" || norm === "danger-full-access") return "danger-full-access";
	if (norm === "auto" || norm === "auto_review" || norm === "workspace-write") return "workspace-write";
	if (norm === "ask" || norm === "user" || norm === "read-only") return "read-only";
	return "";
}

export function dshPresetToMode(preset) {
	const norm = String(preset ?? "").trim().toLowerCase();
	if (norm === "danger-full-access" || norm === "yolo") return "yolo";
	if (norm === "workspace-write" || norm === "auto") return "auto";
	if (norm === "read-only" || norm === "ask") return "ask";
	return "";
}

/** Parse daemon ISO-8601 string or epoch timestamp into non-negative safe integer ms. */
export function parseDaemonTimestampMs(raw, fallbackMs = Date.now()) {
	const safeFallback = Number.isSafeInteger(fallbackMs) && fallbackMs >= 0 ? fallbackMs : Math.max(0, Math.floor(Date.now()));
	if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
		const ms = raw > 1e12 ? raw : raw * 1000;
		return Math.max(0, Math.floor(ms));
	}
	if (typeof raw === "string") {
		const trimmed = raw.trim();
		if (!trimmed) return safeFallback;
		const hasTz = /(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(trimmed);
		const normalized = trimmed.includes("T") || trimmed.includes(" ") ? (hasTz ? trimmed : `${trimmed.replace(" ", "T")}Z`) : trimmed;
		const parsed = Date.parse(normalized);
		if (Number.isFinite(parsed) && parsed >= 0) return Math.floor(parsed);
	}
	return safeFallback;
}

/** Find the highest `turn` number already present in a DSH session event log. */
export function maxTurnNumberInEvents(events) {
	let maxTurn = 0;
	if (!Array.isArray(events)) return maxTurn;
	for (const ev of events) {
		const t = Number(ev?.data?.turn ?? 0);
		if (Number.isFinite(t) && t > maxTurn) maxTurn = Math.floor(t);
	}
	return maxTurn;
}

/**
 * Convert daemon visible chat messages (`{ seq, role, content, timestamp }`) into
 * contiguous, schema-valid DSH v3 session events preserving historical timestamps.
 */
export function buildMirrorTurnEvents(
	messages,
	{ startSeq = 0, startTurn = 1, defaultTimeMs = Date.now(), minTimeMs = 0, idFactory = randomUUID } = {},
) {
	const filtered = (Array.isArray(messages) ? messages : [])
		.map((item) => ({
			seq: Number(item?.seq ?? 0),
			role: item?.role === "assistant" ? "assistant" : item?.role === "user" ? "user" : "",
			kind: typeof item?.kind === "string" ? item.kind : "",
			jobName: typeof item?.job_name === "string" ? item.job_name.trim() : "",
			status: typeof item?.status === "string" ? item.status.trim().toLowerCase() : "",
			text: String(item?.content ?? ""),
			time: parseDaemonTimestampMs(item?.timestamp, defaultTimeMs),
		}))
		.filter((item) => item.role && item.text.trim().length > 0);

	/* Pair adjacent user + assistant messages into single DSH turns for crisp rendering.
	 * For `cron_result` notices, synthesize a compact trigger header (`user/message`) so
	 * DSH natively updates `lastPromptAt` & `api-session/activity`, bubbling the Thread
	 * straight to the top of the chronological sidebar. */
	const groups = [];
	for (let i = 0; i < filtered.length; i += 1) {
		const cur = filtered[i];
		if (cur.kind === "cron_result") {
			const jobLabel = cur.jobName || "定时任务";
			const failed = cur.status && !["finished", "ok", "success", "completed"].includes(cur.status);
			groups.push({
				user: {
					...cur,
					role: "user",
					text: `[定时任务] ${jobLabel}${failed ? "（失败）" : ""}`,
				},
				assistant: cur,
			});
			continue;
		}
		if (cur.role === "user") {
			const next = filtered[i + 1];
			if (next && next.role === "assistant" && next.kind !== "cron_result") {
				groups.push({ user: cur, assistant: next });
				i += 1;
			} else {
				groups.push({ user: cur, assistant: null });
			}
		} else {
			groups.push({ user: null, assistant: cur });
		}
	}

	const events = [];
	let seq = Math.max(0, Math.floor(Number(startSeq) || 0));
	let turn = Math.max(1, Math.floor(Number(startTurn) || 1));
	let prevTime = Math.max(0, Math.floor(Number(minTimeMs) || 0));
	const mono = (candidate) => {
		const ts = Math.max(prevTime, Math.max(0, Math.floor(candidate)));
		prevTime = ts;
		return ts;
	};

	for (const group of groups) {
		const startTs = mono(group.user?.time ?? group.assistant?.time ?? defaultTimeMs);
		events.push({
			type: "turn/start",
			seq: seq++,
			time: startTs,
			data: { turn },
		});
		events.push({
			type: "step/start",
			seq: seq++,
			time: startTs,
			data: { turn, step: 1 },
		});
		if (group.user) {
			const userTs = mono(group.user.time);
			events.push({
				type: "user/message",
				seq: seq++,
				time: userTs,
				data: {
					role: "user",
					id: String(idFactory()),
					content: [{ type: "text", text: group.user.text }],
					source: { kind: "user" },
				},
				surfaceOp: "append",
			});
		}
		if (group.assistant) {
			const assistantTs = mono(group.assistant.time);
			events.push({
				type: "assistant/message",
				seq: seq++,
				time: assistantTs,
				data: {
					turn,
					step: 1,
					message: {
						role: "assistant",
						id: String(idFactory()),
						content: [{ type: "text", text: group.assistant.text }],
						source: { kind: "model", provider: "mbot", model: "mbot" },
					},
					stream: [
						{ type: "chunk", time: assistantTs, chunk: { type: "block-start", index: 0, blockType: "text" } },
						{ type: "text-chunks", time0: assistantTs, index: 0, dt: [], texts: [group.assistant.text] },
						{ type: "chunk", time: assistantTs, chunk: { type: "finish", reason: { kind: "stop" } } },
					],
				},
				surfaceOp: "append",
			});
		}
		const endTs = mono(group.assistant?.time ?? group.user?.time ?? startTs);
		events.push({
			type: "step/end",
			seq: seq++,
			time: endTs,
			data: { turn, step: 1 },
		});
		events.push({
			type: "turn/end",
			seq: seq++,
			time: endTs,
			data: { turn, reason: { kind: "completed" } },
		});
		turn += 1;
	}

	return events;
}
