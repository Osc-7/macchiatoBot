/**
 * 中断（停止 / 插话发送 / stall 超时）时的 daemon 取消与 `lastSyncedSeq` 对齐。
 *
 * daemon 在取消时会把已完成步骤原子提交为 `status="interrupted"` 并推进 `head_seq`。
 * 这里在关闭 `LabTurn` 之前显式发起带鉴权的 `thread_cancel`，等待 daemon 落盘完毕后
 * 立刻同步 `lastSyncedSeq`，避免：
 *   1. `thread-sync.js` 5 秒后把同一轮中断消息重复镜像回 DSH；
 *   2. 「插话发送」触发的下一轮与上一轮中断提交发生竞态。
 */
import { getPinnedThreadEntry, updatePinnedThreadMeta } from "./config.js";
import { MbotLink, authenticateDsh } from "./wire.js";
import { parseDaemonTimestampMs } from "./title-format.js";

function extractEventUserText(ev) {
	const content = ev?.data?.content;
	if (typeof content === "string") return content.trim();
	if (!Array.isArray(content)) return "";
	return content
		.filter((b) => b && b.type === "text" && typeof b.text === "string")
		.map((b) => b.text)
		.join("")
		.trim();
}

/**
 * 显式通知 daemon 取消当前回合，等待其完成 `interrupted` 部分提交，并单调推进 `lastSyncedSeq`。
 * 始终在 `lab.close()` 之前调用，保证 `isDshTurnActive` 仍为 true。
 */
export async function cancelAndSyncHead(
	lab,
	{
		openLink = (sock) => MbotLink.open(sock, { timeoutMs: 5_000 }),
		authFn = authenticateDsh,
		getPinned = getPinnedThreadEntry,
		updateMeta = updatePinnedThreadMeta,
		timeoutMs = 10_000,
	} = {},
) {
	if (!lab || lab.config?.canned) return null;
	const tid = String(lab.threadId || "").trim();
	const sid = String(lab.dshSessionId || "").trim();
	if (!tid || !sid || !lab.config?.socket) return null;
	const cancelClientId = `${String(lab.clientId || sid)}:cancel`;
	let link = null;
	try {
		link = await openLink(lab.config.socket);
		await authFn(link, {
			clientId: cancelClientId,
			config: lab.config,
			ensureThread: false,
			timeoutMs: Math.min(5_000, timeoutMs),
		});
		const res = await link.request(
			"thread_cancel",
			{ client_id: cancelClientId, thread_id: tid },
			{ timeoutMs },
		);
		const rawHead = Number(res?.head_seq);
		if (Number.isFinite(rawHead) && rawHead > 0) {
			const nextSeq = Math.floor(rawHead);
			const prev = Number(getPinned(sid)?.lastSyncedSeq ?? 0);
			if (!Number.isFinite(prev) || nextSeq > prev) {
				updateMeta(sid, { lastSyncedSeq: nextSeq });
			}
			return { cancelled: Boolean(res?.cancelled), headSeq: nextSeq, status: String(res?.status || "") };
		}
		return { cancelled: Boolean(res?.cancelled), headSeq: 0, status: String(res?.status || "") };
	} catch (error) {
		lab.log?.(`中断同步 head_seq 失败（将由后续同步兜底去重）：${String(error?.message || error)}`);
		return null;
	} finally {
		link?.close?.();
	}
}

/**
 * 兜底去重：若极端断网/崩溃导致 `lastSyncedSeq` 未能推进，跳过 daemon `thread_history` 开头
 * 已经由本 DSH 会话原生记录过的同一条 `channel_id="dsh"` 尾部轮次（及其紧随的 assistant 回复）。
 */
export function filterAlreadyMirroredTail(rows, existingEvents, { maxSkewMs = 120_000 } = {}) {
	if (!Array.isArray(rows) || rows.length === 0) return [];
	if (!Array.isArray(existingEvents) || existingEvents.length === 0) return rows;

	let lastUserEv = null;
	for (let i = existingEvents.length - 1; i >= 0; i -= 1) {
		const ev = existingEvents[i];
		if (ev?.type === "user/message") {
			lastUserEv = ev;
			break;
		}
	}
	if (!lastUserEv) return rows;
	const localText = extractEventUserText(lastUserEv);
	const localTime = Number(lastUserEv.time ?? 0);
	if (!localText) return rows;

	const first = rows[0];
	const firstChannel = String(first?.channel_id ?? "").trim().toLowerCase();
	if (first?.role !== "user" || (firstChannel !== "dsh" && firstChannel !== "web")) {
		return rows;
	}
	const remoteText = String(first?.content ?? "").trim();
	if (!remoteText || remoteText !== localText) return rows;
	const remoteTime = parseDaemonTimestampMs(first?.timestamp, 0);
	if (localTime > 0 && remoteTime > 0 && Math.abs(remoteTime - localTime) > maxSkewMs) {
		return rows;
	}

	const rawFirstTurnId = Number(first?.turn_id ?? 0);
	const firstTurnId = Number.isFinite(rawFirstTurnId) && rawFirstTurnId > 0 ? Math.floor(rawFirstTurnId) : 0;
	let skip = 1;
	while (skip < rows.length) {
		const next = rows[skip];
		const kind = String(next?.kind ?? "");
		const rawNextTurnId = Number(next?.turn_id ?? 0);
		const nextTurnId = Number.isFinite(rawNextTurnId) && rawNextTurnId > 0 ? Math.floor(rawNextTurnId) : 0;
		if (firstTurnId > 0 && nextTurnId > 0 && nextTurnId !== firstTurnId) {
			break;
		}
		if (next?.role === "assistant" && kind !== "cron_result" && kind !== "digest_card") {
			skip += 1;
			continue;
		}
		break;
	}
	return rows.slice(skip);
}
