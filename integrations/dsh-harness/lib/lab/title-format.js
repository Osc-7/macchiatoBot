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

const SOURCE_CHANNEL_SLUG_RE = /^[a-z0-9_-]{1,24}$/;
const WEB_CHANNELS = new Set(["", "dsh", "web"]);

/** Encode non-web origin channel into mirrored `user/message` id (`mbot-src-<ch>-<uuid>`). */
export function buildMirroredUserMessageId(channelId, rawId) {
	const base = String(rawId || "");
	const ch = String(channelId ?? "").trim().toLowerCase();
	if (!ch || WEB_CHANNELS.has(ch) || !SOURCE_CHANNEL_SLUG_RE.test(ch)) return base;
	return `mbot-src-${ch}-${base}`;
}

function stripMarkdownPreview(text) {
	return String(text ?? "")
		.replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
		.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
		.replace(/`([^`]+)`/g, "$1")
		.replace(/(^|\n)\s{0,3}#{1,6}\s+/g, "$1")
		.replace(/(\*\*|__|\*|~~)/g, "")
		.replace(/\s+/g, " ")
		.trim();
}

function summarizeFirstLine(text, maxChars = 90) {
	const firstLine = String(text ?? "")
		.split(/\r?\n/)
		.map((l) => stripMarkdownPreview(l))
		.find(Boolean);
	if (!firstLine) return "";
	const cut = firstLine.split(/[。！？]/, 1)[0]?.trim() || firstLine;
	return cut.length > maxChars ? `${cut.slice(0, maxChars - 1).trim()}…` : cut;
}

/**
 * Convert daemon visible chat messages (`{ seq, role, content, timestamp, channel_id, kind, ... }`)
 * into contiguous, schema-valid DSH v3 session events preserving historical timestamps.
 *
 * `digest_card` and `cron_result` notices are emitted as native `command/run` + `command/done`
 * pairs (`name: "mbot-digest"`) so `client.js` renders them as sleek single-line collapsible
 * cards via `conversation.chat.commandview` without inflating turn counts or adding fake bubbles.
 */
export function buildMirrorTurnEvents(
	messages,
	{ startSeq = 0, startTurn = 1, defaultTimeMs = Date.now(), minTimeMs = 0, idFactory = randomUUID } = {},
) {
	const filtered = (Array.isArray(messages) ? messages : [])
		.map((item) => {
			const rawTurnId = Number(item?.turn_id ?? 0);
			return {
				seq: Number(item?.seq ?? 0),
				turnId: Number.isFinite(rawTurnId) && rawTurnId > 0 ? Math.floor(rawTurnId) : 0,
				role: item?.role === "assistant" ? "assistant" : item?.role === "user" ? "user" : "",
				kind: typeof item?.kind === "string" ? item.kind : "",
				category: typeof item?.category === "string" ? item.category.trim().toLowerCase() : "",
				channelId: typeof item?.channel_id === "string" ? item.channel_id.trim().toLowerCase() : "",
				title: typeof item?.title === "string" ? item.title.trim() : "",
				summary: typeof item?.summary === "string" ? item.summary.trim() : "",
				bullets: Array.isArray(item?.bullets)
					? item.bullets.map((b) => String(b ?? "").trim()).filter(Boolean)
					: [],
				sourceThreadId: typeof item?.source_thread_id === "string" ? item.source_thread_id.trim() : "",
				sourceRef: typeof item?.source_ref === "string" ? item.source_ref.trim() : "",
				digestKey: typeof item?.digest_key === "string" ? item.digest_key.trim() : "",
				seqRange: Array.isArray(item?.seq_range) ? item.seq_range : [],
				jobName: typeof item?.job_name === "string" ? item.job_name.trim() : "",
				status: typeof item?.status === "string" ? item.status.trim().toLowerCase() : "",
				attachmentType: typeof item?.attachment_type === "string" ? item.attachment_type.trim().toLowerCase() : "",
				attachmentPath: typeof item?.path === "string" ? item.path.trim() : "",
				attachmentUrl: typeof item?.url === "string" ? item.url.trim() : "",
				fileName: typeof item?.file_name === "string" ? item.file_name.trim() : "",
				description: typeof item?.description === "string" ? item.description.trim() : "",
				text: String(item?.content ?? ""),
				time: parseDaemonTimestampMs(item?.timestamp, defaultTimeMs),
			};
		})
		.filter(
			(item) =>
				item.role &&
				(item.text.trim().length > 0 ||
					item.bullets.length > 0 ||
					(item.kind === "reply_attachment" && (item.attachmentPath || item.attachmentUrl))),
		);

	const isDigestKind = (item) => item.kind === "digest_card" || item.kind === "cron_result";
	const isAttachmentKind = (item) => item.kind === "reply_attachment";

	const groups = [];
	for (let i = 0; i < filtered.length; i += 1) {
		const cur = filtered[i];
		if (isDigestKind(cur)) {
			groups.push({ digest: cur });
			continue;
		}
		if (cur.role === "user") {
			const assistants = [];
			const attachments = [];
			if (cur.turnId > 0) {
				while (i + 1 < filtered.length) {
					const next = filtered[i + 1];
					if (isDigestKind(next) || next.role !== "assistant") break;
					if (next.turnId > 0 && next.turnId !== cur.turnId) break;
					if (isAttachmentKind(next)) attachments.push(next);
					else assistants.push(next);
					i += 1;
					if (next.turnId === 0 && !isAttachmentKind(next)) break;
				}
			} else {
				while (i + 1 < filtered.length && isAttachmentKind(filtered[i + 1])) {
					attachments.push(filtered[i + 1]);
					i += 1;
				}
				const next = filtered[i + 1];
				if (next && next.role === "assistant" && !isDigestKind(next) && !isAttachmentKind(next)) {
					assistants.push(next);
					i += 1;
				}
				while (i + 1 < filtered.length && isAttachmentKind(filtered[i + 1])) {
					attachments.push(filtered[i + 1]);
					i += 1;
				}
			}
			groups.push({ user: cur, assistants, attachments });
		} else {
			const assistants = [];
			const attachments = [];
			if (isAttachmentKind(cur)) attachments.push(cur);
			else assistants.push(cur);
			if (cur.turnId > 0) {
				while (i + 1 < filtered.length) {
					const next = filtered[i + 1];
					if (isDigestKind(next) || next.role !== "assistant" || next.turnId !== cur.turnId) break;
					if (isAttachmentKind(next)) attachments.push(next);
					else assistants.push(next);
					i += 1;
				}
			} else if (isAttachmentKind(cur)) {
				while (i + 1 < filtered.length && isAttachmentKind(filtered[i + 1])) {
					attachments.push(filtered[i + 1]);
					i += 1;
				}
				const next = filtered[i + 1];
				if (next && next.role === "assistant" && !isDigestKind(next) && !isAttachmentKind(next)) {
					assistants.push(next);
					i += 1;
				}
			}
			groups.push({ user: null, assistants, attachments });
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
		if (group.digest) {
			const d = group.digest;
			const isCron = d.kind === "cron_result";
			const category = d.category || (isCron ? "cron" : "topic");
			const title = d.title || (isCron ? d.jobName || "定时任务" : "话题结论");
			const status = d.status || "finished";
			const failed = Boolean(status && !["finished", "ok", "success", "completed", "archived", "updated"].includes(status));
			const summary = d.summary || summarizeFirstLine(d.text, 96) || title;
			const cmdId = `mbot-digest-${String(idFactory())}`;
			const runTs = mono(d.time);
			const meta = {
				category,
				title,
				summary,
				status,
				...(d.bullets.length > 0 ? { bullets: d.bullets } : {}),
				...(d.sourceThreadId ? { sourceThreadId: d.sourceThreadId } : {}),
				...(d.sourceRef ? { sourceRef: d.sourceRef } : {}),
				...(d.digestKey ? { digestKey: d.digestKey } : {}),
				...(d.seqRange.length === 2 ? { seqRange: d.seqRange } : {}),
				time: runTs,
			};
			events.push({
				type: "command/run",
				seq: seq++,
				time: runTs,
				data: {
					commandId: cmdId,
					name: "mbot-digest",
					args: JSON.stringify(meta),
					source: { kind: "user" },
				},
			});
			events.push({
				type: "command/done",
				seq: seq++,
				time: runTs,
				data: {
					commandId: cmdId,
					kind: failed ? "error" : "success",
					text: d.text.trim() || summary,
				},
			});
			continue;
		}
		const rawAssistants = Array.isArray(group.assistants) ? group.assistants : [];
		const rawAttachments = Array.isArray(group.attachments) ? group.attachments : [];
		const presentedFiles = [];
		const seenPresented = new Set();
		const urlFallbackLines = [];
		for (const att of rawAttachments) {
			const p = att.attachmentPath;
			const u = att.attachmentUrl;
			if (p && !/^https?:\/\//i.test(p)) {
				if (seenPresented.has(p)) continue;
				seenPresented.add(p);
				const baseAt = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
				const base = baseAt === -1 ? p : p.slice(baseAt + 1);
				let desc = att.description;
				if (!desc && att.fileName && att.fileName !== base) desc = att.fileName;
				presentedFiles.push(desc ? { path: p, description: desc } : { path: p });
			} else if (u && /^https?:\/\//i.test(u)) {
				const lbl = (att.fileName || u).replaceAll("\\", "\\\\").replaceAll("[", "\\[").replaceAll("]", "\\]");
				urlFallbackLines.push(`- [${lbl}](${u})`);
			}
		}

		const assistants = rawAssistants.map((a) => ({ ...a }));
		if (urlFallbackLines.length > 0) {
			const suffix = `**附件链接：**\n${urlFallbackLines.join("\n")}`;
			if (assistants.length > 0) {
				const last = assistants[assistants.length - 1];
				last.text = last.text.trim() ? `${last.text}\n\n${suffix}` : suffix;
			} else {
				assistants.push({
					role: "assistant",
					text: suffix,
					time: rawAttachments[0]?.time ?? defaultTimeMs,
				});
			}
		} else if (presentedFiles.length > 0 && assistants.length === 0) {
			assistants.push({
				role: "assistant",
				text: `已交付 ${presentedFiles.length} 个文件。`,
				time: rawAttachments[0]?.time ?? defaultTimeMs,
			});
		}

		const startTs = mono(group.user?.time ?? assistants[0]?.time ?? rawAttachments[0]?.time ?? defaultTimeMs);
		events.push({
			type: "turn/start",
			seq: seq++,
			time: startTs,
			data: { turn },
		});
		if (assistants.length === 0) {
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
						id: buildMirroredUserMessageId(group.user.channelId, idFactory()),
						content: [{ type: "text", text: group.user.text }],
						source: { kind: "user" },
					},
					surfaceOp: "append",
				});
			}
			const endTs = mono(group.user?.time ?? startTs);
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
			continue;
		}
		let lastStepTs = startTs;
		for (let idx = 0; idx < assistants.length; idx += 1) {
			const assistant = assistants[idx];
			const step = idx + 1;
			const isLastStep = idx === assistants.length - 1;
			const stepStartTs = mono(idx === 0 ? (group.user?.time ?? assistant.time) : assistant.time);
			events.push({
				type: "step/start",
				seq: seq++,
				time: stepStartTs,
				data: { turn, step },
			});
			if (idx === 0 && group.user) {
				const userTs = mono(group.user.time);
				events.push({
					type: "user/message",
					seq: seq++,
					time: userTs,
					data: {
						role: "user",
						id: buildMirroredUserMessageId(group.user.channelId, idFactory()),
						content: [{ type: "text", text: group.user.text }],
						source: { kind: "user" },
					},
					surfaceOp: "append",
				});
			}
			/* 必须在末条 closing assistant/message 之前落库，满足 ui-deliverables 的 file.seq < owner.seq。 */
			if (isLastStep && presentedFiles.length > 0) {
				const delivTs = mono(assistant.time);
				events.push({
					type: "deliverables/presented",
					seq: seq++,
					time: delivTs,
					data: {
						turn,
						callId: `mbot-deliver-mirror-${turn}-${step}`,
						files: presentedFiles,
					},
				});
			}
			const assistantTs = mono(assistant.time);
			events.push({
				type: "assistant/message",
				seq: seq++,
				time: assistantTs,
				data: {
					turn,
					step,
					message: {
						role: "assistant",
						id: String(idFactory()),
						content: [{ type: "text", text: assistant.text }],
						source: { kind: "model", provider: "mbot", model: "mbot" },
					},
					stream: [
						{ type: "chunk", time: assistantTs, chunk: { type: "block-start", index: 0, blockType: "text" } },
						{ type: "text-chunks", time0: assistantTs, index: 0, dt: [], texts: [assistant.text] },
						{ type: "chunk", time: assistantTs, chunk: { type: "finish", reason: { kind: "stop" } } },
					],
				},
				surfaceOp: "append",
			});
			lastStepTs = mono(assistantTs);
			events.push({
				type: "step/end",
				seq: seq++,
				time: lastStepTs,
				data: { turn, step },
			});
		}
		events.push({
			type: "turn/end",
			seq: seq++,
			time: lastStepTs,
			data: { turn, reason: { kind: "completed" } },
		});
		turn += 1;
	}

	return events;
}
