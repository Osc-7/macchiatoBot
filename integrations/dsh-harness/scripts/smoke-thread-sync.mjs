#!/usr/bin/env node
/**
 * 离线验证 DSH 统一 Thread 同步、动态 `@<machine>` 展示标签、手动重命名防循环与去重逻辑。
 * 不依赖 `@deepseek-ai/*` 与真实 daemon。
 */
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const tempHome = mkdtempSync(join(tmpdir(), "dsh-thread-sync-"));
process.env.DSH_HOME = tempHome;

try {
	const {
		buildMirroredUserMessageId,
		buildMirrorTurnEvents,
		dshPresetToMode,
		extractRemoteLogin,
		extractRemotePath,
		isPlaceholderTitle,
		maxTurnNumberInEvents,
		modeToDshPreset,
		parseDaemonTimestampMs,
		stripDisplayBadge,
	} = await import("../lib/lab/title-format.js");
	const {
		getPinnedThreadEntry,
		setPinnedThread,
		updatePinnedThreadMeta,
	} = await import("../lib/lab/config.js");
	const {
		clearDshTurnActive,
		isDaemonArchiveSuppressed,
		isDshTurnActive,
		markDshTurnActive,
		registerThreadSyncHandler,
		triggerThreadSync,
		withSuppressedDaemonArchive,
	} = await import("../lib/lab/sync-bus.js");
	const { chooseSyncedDisplayTitle, resolveManualRename } = await import("../lib/thread-sync.js");

	/* 1. Placeholder detection */
	assert.equal(isPlaceholderTitle(""), true);
	assert.equal(isPlaceholderTitle("dsh-4419dcd153ea"), true);
	assert.equal(isPlaceholderTitle("新会话"), true);
	assert.equal(isPlaceholderTitle("新对话"), true);
	assert.equal(isPlaceholderTitle("Untitled"), true);
	assert.equal(isPlaceholderTitle("飞书"), false);
	assert.equal(isPlaceholderTitle("CLI"), false);
	assert.equal(isPlaceholderTitle("主对话"), false);
	assert.equal(isPlaceholderTitle("暑研面试跟进"), false);

	/* 2. Remote workspace metadata extraction (titles stay clean; badges render as UI tags) */
	assert.equal(extractRemoteLogin(null), "");
	assert.equal(extractRemoteLogin({ login: "macbook" }), "macbook");
	assert.equal(extractRemotePath(null), "");
	assert.equal(extractRemotePath({ resolved_path: "/Users/alice", requested_path: "~" }), "/Users/alice");
	assert.equal(extractRemotePath({ requested_path: "/srv/work" }), "/srv/work");
	assert.equal(extractRemotePath({ path: "/tmp/demo" }), "/tmp/demo");

	/* 3. Legacy @<login> stripping on manual rename (keeps unrelated @mentions intact; displayTitle stays clean) */
	assert.equal(stripDisplayBadge("论文讨论 @macbook", "macbook"), "论文讨论");
	assert.equal(stripDisplayBadge("联系 @alice", "macbook"), "联系 @alice");
	assert.equal(stripDisplayBadge("@macbook", "macbook"), "@macbook");

	const now = Date.now();
	const onRemote = resolveManualRename(
		"暑研跟进 @macbook",
		{ lastRemoteLogin: "macbook", recentRemoteLogin: "macbook", recentRemoteAt: now },
		now,
	);
	assert.deepEqual(onRemote, {
		cleanTitle: "暑研跟进",
		displayTitle: "暑研跟进",
		activeLogin: "macbook",
	});

	const onRemoteUserRemovedBadge = resolveManualRename(
		"暑研跟进",
		{ lastRemoteLogin: "macbook" },
		now,
	);
	assert.deepEqual(onRemoteUserRemovedBadge, {
		cleanTitle: "暑研跟进",
		displayTitle: "暑研跟进",
		activeLogin: "macbook",
	});

	const justSwitchedLocal = resolveManualRename(
		"暑研跟进 @macbook",
		{ lastRemoteLogin: "", recentRemoteLogin: "macbook", recentRemoteAt: now - 5_000 },
		now,
	);
	assert.deepEqual(justSwitchedLocal, {
		cleanTitle: "暑研跟进",
		displayTitle: "暑研跟进",
		activeLogin: "",
	});

	/* 4. Avoid flashing ugly dsh-<hex> while small model auto-naming is pending, and migrate legacy @<login> */
	assert.equal(
		chooseSyncedDisplayTitle({
			daemonBaseTitle: "dsh-c84fa03942b3",
			remoteLogin: "macbook",
			currentDshTitle: "hello",
		}),
		"hello",
	);
	assert.equal(
		chooseSyncedDisplayTitle({
			daemonBaseTitle: "dsh-c84fa03942b3",
			remoteLogin: "",
			currentDshTitle: "hello @macbook",
			knownLogins: ["macbook"],
		}),
		"hello",
	);
	assert.equal(
		chooseSyncedDisplayTitle({
			daemonBaseTitle: "暑研面试跟进",
			remoteLogin: "macbook",
			currentDshTitle: "暑研面试跟进 @macbook",
			knownLogins: ["macbook"],
		}),
		"暑研面试跟进",
	);
	assert.equal(
		chooseSyncedDisplayTitle({
			daemonBaseTitle: "暑研面试跟进",
			remoteLogin: "",
			currentDshTitle: "暑研面试跟进 @macbook",
			knownLogins: ["macbook"],
		}),
		"暑研面试跟进",
	);

	/* 5. Timestamp parsing & chronological mirror event construction */
	const t1 = parseDaemonTimestampMs("2026-11-29T17:32:00+00:00");
	const t2 = parseDaemonTimestampMs("2026-12-04T04:53:00+00:00");
	assert.ok(t2 > t1);
	const events = buildMirrorTurnEvents(
		[
			{ seq: 1, role: "user", content: "第一句", timestamp: "2026-12-04T01:00:00+00:00" },
			{ seq: 2, role: "assistant", content: "第一答", timestamp: "2026-12-04T01:00:04+00:00" },
			{ seq: 3, role: "user", content: "   ", timestamp: "2026-12-04T01:00:05+00:00" },
			{ seq: 4, role: "assistant", content: "独立通知", timestamp: "2026-12-04T02:00:00+00:00" },
		],
		{ startSeq: 10, startTurn: 3 },
	);
	assert.equal(events[0].seq, 10);
	assert.equal(events[0].type, "turn/start");
	assert.equal(events[0].data.turn, 3);
	assert.equal(events.at(-1).type, "turn/end");
	assert.equal(events.at(-1).data.turn, 4);
	assert.equal(maxTurnNumberInEvents(events), 4);
	for (let i = 1; i < events.length; i += 1) {
		assert.equal(events[i].seq, events[i - 1].seq + 1);
		assert.ok(events[i].time >= events[i - 1].time);
	}

	/* 6. Pinned thread metadata preserves lastSyncedSeq on same-thread reuse and resets on switch */
	setPinnedThread("session-1", "t_a", { ownerRef: "p_1", lastSyncedSeq: 18, lastRemoteLogin: "macbook" });
	setPinnedThread("session-1", "t_a", { ownerRef: "p_1" });
	assert.equal(getPinnedThreadEntry("session-1")?.lastSyncedSeq, 18);
	updatePinnedThreadMeta("session-1", { lastSyncedSeq: 22 });
	assert.equal(getPinnedThreadEntry("session-1")?.lastSyncedSeq, 22);
	setPinnedThread("session-1", "t_b", { ownerRef: "p_1" });
	assert.equal(getPinnedThreadEntry("session-1")?.lastSyncedSeq, undefined);

	/* 7. Sync bus active-turn refcount, archive-echo suppression, and trigger dispatch */
	assert.equal(isDshTurnActive("session-1"), false);
	markDshTurnActive("session-1");
	markDshTurnActive("session-1");
	assert.equal(isDshTurnActive("session-1"), true);
	clearDshTurnActive("session-1");
	assert.equal(isDshTurnActive("session-1"), true);
	clearDshTurnActive("session-1");
	assert.equal(isDshTurnActive("session-1"), false);

	assert.equal(isDaemonArchiveSuppressed("session-1"), false);
	await withSuppressedDaemonArchive("session-1", async () => {
		assert.equal(isDaemonArchiveSuppressed("session-1"), true);
	});
	assert.equal(isDaemonArchiveSuppressed("session-1"), false);

	const calls = [];
	const dispose = registerThreadSyncHandler((opts) => calls.push(opts));
	triggerThreadSync({ titleOnly: true });
	assert.deepEqual(calls, [{ titleOnly: true }]);
	dispose();
	triggerThreadSync({ titleOnly: false });
	assert.equal(calls.length, 1);

	/* 8. Permission mode ↔ DSH preset bidirectional mapping */
	assert.equal(modeToDshPreset("ask"), "read-only");
	assert.equal(modeToDshPreset("auto"), "workspace-write");
	assert.equal(modeToDshPreset("yolo"), "danger-full-access");
	assert.equal(dshPresetToMode("read-only"), "ask");
	assert.equal(dshPresetToMode("workspace-write"), "auto");
	assert.equal(dshPresetToMode("danger-full-access"), "yolo");
	assert.equal(dshPresetToMode("custom"), "");

	/* 9. cron_result & digest_card emit native command/run + command/done (`mbot-digest`) without fake bubbles */
	const cronEvents = buildMirrorTurnEvents(
		[
			{
				seq: 50,
				role: "assistant",
				kind: "cron_result",
				job_name: "morning_update",
				status: "finished",
				content: "今日日程：10:00 组会",
				timestamp: "2026-12-04T23:00:00+00:00",
			},
			{
				seq: 51,
				role: "assistant",
				kind: "cron_result",
				job_name: "daily_memory_sync",
				status: "failed",
				content: "同步失败：超时",
				timestamp: "2026-12-04T23:05:00+00:00",
			},
			{
				seq: 52,
				role: "assistant",
				kind: "digest_card",
				category: "topic",
				title: "部署 Nginx 代理",
				summary: "已完成 18767 端口 TLS 反代",
				bullets: ["新增 websocket upgrade header", "reload 后 200 正常"],
				source_thread_id: "t_topic_nginx",
				status: "archived",
				digest_key: "topic:t_topic_nginx:1-12",
				seq_range: [1, 12],
				content: "已完成 18767 端口 TLS 反代\n- 新增 websocket upgrade header",
				timestamp: "2026-12-04T23:10:00+00:00",
			},
			{
				seq: 53,
				role: "user",
				channel_id: "feishu",
				content: "手机上发一条",
				timestamp: "2026-12-04T23:11:00+00:00",
			},
			{
				seq: 54,
				role: "assistant",
				content: "收到",
				timestamp: "2026-12-04T23:11:02+00:00",
			},
		],
		{ startSeq: 0, startTurn: 1 },
	);
	const cmdRuns = cronEvents.filter((e) => e.type === "command/run");
	const cmdDones = cronEvents.filter((e) => e.type === "command/done");
	assert.equal(cmdRuns.length, 3);
	assert.equal(cmdDones.length, 3);
	for (let i = 0; i < 3; i += 1) {
		assert.equal(cmdRuns[i].data.name, "mbot-digest");
		assert.deepEqual(cmdRuns[i].data.source, { kind: "user" });
		assert.equal(cmdDones[i].data.commandId, cmdRuns[i].data.commandId);
	}
	const cronOkMeta = JSON.parse(cmdRuns[0].data.args);
	assert.equal(cronOkMeta.category, "cron");
	assert.equal(cronOkMeta.title, "morning_update");
	assert.equal(cmdDones[0].data.kind, "success");
	assert.equal(cmdDones[0].data.text, "今日日程：10:00 组会");
	assert.equal(cmdDones[1].data.kind, "error");
	const topicMeta = JSON.parse(cmdRuns[2].data.args);
	assert.equal(topicMeta.category, "topic");
	assert.equal(topicMeta.title, "部署 Nginx 代理");
	assert.equal(topicMeta.status, "archived");
	assert.equal(topicMeta.sourceThreadId, "t_topic_nginx");
	assert.deepEqual(topicMeta.bullets, ["新增 websocket upgrade header", "reload 后 200 正常"]);
	assert.deepEqual(topicMeta.seqRange, [1, 12]);
	assert.equal(cmdDones[2].data.kind, "success");

	/* Only real user/assistant turn increments turn count; non-web channel encoded in message id */
	const cronUsers = cronEvents.filter((e) => e.type === "user/message");
	assert.equal(cronUsers.length, 1);
	assert.equal(maxTurnNumberInEvents(cronEvents), 1);
	assert.ok(cronUsers[0].data.id.startsWith("mbot-src-feishu-"));
	assert.equal(buildMirroredUserMessageId("feishu", "u-1"), "mbot-src-feishu-u-1");
	assert.equal(buildMirroredUserMessageId("cli", "u-2"), "mbot-src-cli-u-2");
	assert.equal(buildMirroredUserMessageId("dsh", "u-3"), "u-3");
	assert.equal(buildMirroredUserMessageId("web", "u-4"), "u-4");
	assert.equal(buildMirroredUserMessageId("", "u-5"), "u-5");

	/* 10. selectStaleBlankSessions: pre-boot orphan, post-boot duplicate, idle detached, and safety guards */
	const { selectStaleBlankSessions } = await import("../lib/thread-sync.js");
	const bootAt = 1_000_000;
	const nowAt = bootAt + 40 * 60_000;
	const pruned = selectStaleBlankSessions({
		bootStartedAt: bootAt,
		nowMs: nowAt,
		idleGraceMs: 30 * 60_000,
		candidates: [
			{ sessionId: "s-preboot-blank", createdAtMs: bootAt - 60_000, lastEventMs: bootAt - 10_000, hasTurn: false, hasExplicitTitle: false, isLive: true },
			{ sessionId: "s-preboot-real", createdAtMs: bootAt - 60_000, lastEventMs: bootAt - 10_000, hasTurn: true, hasExplicitTitle: false, isLive: false },
			{ sessionId: "s-preboot-pinned", createdAtMs: bootAt - 60_000, lastEventMs: bootAt - 10_000, isPinned: true, hasTurn: false },
			{ sessionId: "s-preboot-titled", createdAtMs: bootAt - 60_000, lastEventMs: bootAt - 10_000, hasExplicitTitle: true, hasTurn: false },
			{ sessionId: "s-preboot-running", createdAtMs: bootAt - 60_000, isRunning: true, hasTurn: false },
			{ sessionId: "s-preboot-subagent", createdAtMs: bootAt - 60_000, isSubagent: true, hasTurn: false },
			{ sessionId: "s-post-dup-old", createdAtMs: bootAt + 1_000, lastEventMs: bootAt + 1_000, hasTurn: false, isLive: true },
			{ sessionId: "s-post-live-newest", createdAtMs: bootAt + 2_000, lastEventMs: bootAt + 2_000, hasTurn: false, isLive: true },
		],
	});
	assert.deepEqual(pruned, ["s-preboot-blank", "s-post-dup-old"]);

	/* Single detached post-boot draft is archived only after idleGraceMs */
	assert.deepEqual(
		selectStaleBlankSessions({
			bootStartedAt: bootAt,
			nowMs: bootAt + 10 * 60_000,
			idleGraceMs: 30 * 60_000,
			candidates: [{ sessionId: "s-fresh", createdAtMs: bootAt + 1_000, lastEventMs: bootAt + 1_000, hasTurn: false, isLive: false }],
		}),
		[],
	);
	assert.deepEqual(
		selectStaleBlankSessions({
			bootStartedAt: bootAt,
			nowMs: bootAt + 35 * 60_000,
			idleGraceMs: 30 * 60_000,
			candidates: [{ sessionId: "s-idle", createdAtMs: bootAt + 1_000, lastEventMs: bootAt + 1_000, hasTurn: false, isLive: false }],
		}),
		["s-idle"],
	);

	/* 11. cancelAndSyncHead monotonic lastSyncedSeq + filterAlreadyMirroredTail fallback dedupe */
	const { cancelAndSyncHead, filterAlreadyMirroredTail } = await import("../lib/lab/cancel.js");
	setPinnedThread("session-cancel-1", "t_cancel_1", { ownerRef: "p_1", lastSyncedSeq: 20 });
	const rpcLog = [];
	let linkClosed = false;
	const cancelRes = await cancelAndSyncHead(
		{
			threadId: "t_cancel_1",
			dshSessionId: "session-cancel-1",
			clientId: "dsh-c1",
			config: { socket: "/tmp/fake.sock" },
		},
		{
			openLink: async () => ({
				async request(method, params) {
					rpcLog.push({ method, params });
					return { cancelled: true, head_seq: 28, status: "interrupted" };
				},
				close() {
					linkClosed = true;
				},
			}),
			authFn: async (_link, opts) => {
				rpcLog.push({ auth: true, ensureThread: opts.ensureThread, clientId: opts.clientId });
			},
		},
	);
	assert.equal(linkClosed, true);
	assert.deepEqual(cancelRes, { cancelled: true, headSeq: 28, status: "interrupted" });
	assert.equal(rpcLog[0].auth, true);
	assert.equal(rpcLog[0].ensureThread, false);
	assert.equal(rpcLog[1].method, "thread_cancel");
	assert.equal(rpcLog[1].params.thread_id, "t_cancel_1");
	assert.equal(getPinnedThreadEntry("session-cancel-1")?.lastSyncedSeq, 28);

	/* Monotonic guard: lower head_seq never rewinds lastSyncedSeq */
	await cancelAndSyncHead(
		{
			threadId: "t_cancel_1",
			dshSessionId: "session-cancel-1",
			clientId: "dsh-c1",
			config: { socket: "/tmp/fake.sock" },
		},
		{
			openLink: async () => ({
				request: async () => ({ cancelled: false, head_seq: 15, status: "idle" }),
				close() {},
			}),
			authFn: async () => {},
		},
	);
	assert.equal(getPinnedThreadEntry("session-cancel-1")?.lastSyncedSeq, 28);

	/* Fallback dedupe strips matching trailing dsh interrupted turn but keeps feishu & digest cards */
	const baseTs = Date.parse("2026-12-07T09:10:00.000Z");
	const existing = [
		{ type: "user/message", time: baseTs, data: { content: [{ type: "text", text: "用阿里云 ASR" }] } },
	];
	const incoming = [
		{ seq: 21, role: "user", channel_id: "dsh", content: "用阿里云 ASR", timestamp: "2026-12-07T09:10:04+00:00" },
		{ seq: 22, role: "assistant", content: "先查一下 autocanvas", timestamp: "2026-12-07T09:10:08+00:00" },
		{ seq: 23, role: "assistant", kind: "digest_card", content: "摘要卡", timestamp: "2026-12-07T09:10:15+00:00" },
		{ seq: 24, role: "user", channel_id: "feishu", content: "用阿里云 ASR", timestamp: "2026-12-07T09:10:20+00:00" },
	];
	const afterDedupe = filterAlreadyMirroredTail(incoming, existing);
	assert.deepEqual(afterDedupe.map((r) => r.seq), [23, 24]);

	/* Never strips feishu message even if text matches within window */
	const feishuOnly = [
		{ seq: 25, role: "user", channel_id: "feishu", content: "用阿里云 ASR", timestamp: "2026-12-07T09:10:05+00:00" },
	];
	assert.deepEqual(filterAlreadyMirroredTail(feishuOnly, existing).map((r) => r.seq), [25]);

	/* Never strips later intentional repeat on dsh outside skew window */
	const laterRepeat = [
		{ seq: 26, role: "user", channel_id: "dsh", content: "用阿里云 ASR", timestamp: "2026-12-07T09:20:00+00:00" },
	];
	assert.deepEqual(filterAlreadyMirroredTail(laterRepeat, existing).map((r) => r.seq), [26]);

	/* 12. Multi-step assistant-only wake turns merge into one DSH turn & never merge across turn_id boundaries */
	const wakeGrouped = buildMirrorTurnEvents(
		[
			{ seq: 100, turn_id: 207, role: "user", channel_id: "dsh", content: "被中断的问题", timestamp: "2026-12-08T09:30:00+00:00" },
			{ seq: 101, turn_id: 208, role: "assistant", content: "先检查一下状态。", timestamp: "2026-12-08T09:36:25+00:00" },
			{ seq: 102, turn_id: 208, role: "assistant", content: "17:36 检查结果：没有新码。", timestamp: "2026-12-08T09:36:53+00:00" },
			{ seq: 103, turn_id: 209, role: "user", channel_id: "feishu", content: "好的", timestamp: "2026-12-08T09:37:04+00:00" },
			{ seq: 104, turn_id: 209, role: "assistant", content: "先 diff 一下。", timestamp: "2026-12-08T09:37:10+00:00" },
			{ seq: 105, turn_id: 209, role: "assistant", content: "已同步上游。", timestamp: "2026-12-08T09:38:19+00:00" },
		],
		{ startSeq: 0, startTurn: 1 },
	);
	assert.equal(wakeGrouped.filter((e) => e.type === "turn/start").length, 3);
	assert.equal(maxTurnNumberInEvents(wakeGrouped), 3);
	/* Turn 1: interrupted user prompt only */
	assert.equal(wakeGrouped.filter((e) => e.type === "assistant/message" && e.data.turn === 1).length, 0);
	/* Turn 2: wake turn has 0 user/message bubbles and 2 assistant steps under one turn */
	const wakeTurnMsgs = wakeGrouped.filter((e) => e.type === "assistant/message" && e.data.turn === 2);
	assert.deepEqual(wakeTurnMsgs.map((e) => e.data.step), [1, 2]);
	assert.equal(wakeGrouped.filter((e) => e.type === "user/message").length, 2);
	/* Turn 3: multi-step feishu turn stays grouped under turn 3 with steps 1 & 2 */
	const feishuTurnMsgs = wakeGrouped.filter((e) => e.type === "assistant/message" && e.data.turn === 3);
	assert.deepEqual(feishuTurnMsgs.map((e) => e.data.step), [1, 2]);

	/* Fallback dedupe stops at turn_id boundary so a following wake assistant reply is never dropped */
	const incomingWithWake = [
		{ seq: 30, turn_id: 50, role: "user", channel_id: "dsh", content: "用阿里云 ASR", timestamp: "2026-12-07T09:10:04+00:00" },
		{ seq: 31, turn_id: 50, role: "assistant", content: "同轮回复", timestamp: "2026-12-07T09:10:08+00:00" },
		{ seq: 32, turn_id: 51, role: "assistant", content: "下一轮定时唤醒回复", timestamp: "2026-12-07T09:15:00+00:00" },
	];
	assert.deepEqual(filterAlreadyMirroredTail(incomingWithWake, existing).map((r) => r.seq), [32]);

	/* 13. Mirrored background-job digest bar + persisted reply_attachment emits deliverables/presented before closing reply */
	const wakeAndAttach = buildMirrorTurnEvents(
		[
			{
				seq: 200,
				turn_id: 212,
				role: "assistant",
				kind: "digest_card",
				category: "job",
				title: "fc-list : family | grep -i pingfang",
				summary: "远程(macbook) 已完成 exit=0 1.2s",
				status: "finished",
				content: "- 任务 ID：`job_1`",
				timestamp: "2026-12-08T11:36:35+00:00",
			},
			{
				seq: 201,
				turn_id: 212,
				role: "assistant",
				kind: "reply_attachment",
				attachment_type: "file",
				path: "/Users/alice/Desktop/quarterly-report.pptx",
				file_name: "quarterly-report.pptx",
				timestamp: "2026-12-08T11:39:07+00:00",
			},
			{
				seq: 202,
				turn_id: 212,
				role: "assistant",
				content: "已更新 PPT 并附上最新版本。",
				timestamp: "2026-12-08T11:39:10+00:00",
			},
		],
		{ startSeq: 0, startTurn: 1 },
	);
	assert.equal(wakeAndAttach[0].type, "command/run");
	assert.equal(wakeAndAttach[0].data.name, "mbot-digest");
	assert.equal(JSON.parse(wakeAndAttach[0].data.args).category, "job");
	assert.equal(wakeAndAttach.filter((e) => e.type === "user/message").length, 0);
	const presentedEv = wakeAndAttach.find((e) => e.type === "deliverables/presented");
	const closingAssistantEv = wakeAndAttach.find((e) => e.type === "assistant/message");
	assert.ok(presentedEv && closingAssistantEv);
	assert.ok(presentedEv.seq < closingAssistantEv.seq, "deliverables/presented must precede closing assistant/message");
	assert.equal(presentedEv.data.turn, closingAssistantEv.data.turn);
	assert.deepEqual(presentedEv.data.files, [{ path: "/Users/alice/Desktop/quarterly-report.pptx" }]);

	/* Attachment-only turn synthesizes a minimal closing assistant message so deliverables card renders */
	const attachOnly = buildMirrorTurnEvents(
		[
			{
				seq: 210,
				turn_id: 213,
				role: "assistant",
				kind: "reply_attachment",
				attachment_type: "image",
				path: "/Users/alice/.macchiato/scratch/iclr_submissions.png",
				timestamp: "2026-12-08T11:40:00+00:00",
			},
		],
		{ startSeq: 0, startTurn: 1 },
	);
	const aoDeliv = attachOnly.find((e) => e.type === "deliverables/presented");
	const aoMsg = attachOnly.find((e) => e.type === "assistant/message");
	assert.ok(aoDeliv && aoMsg && aoDeliv.seq < aoMsg.seq);

	console.log("smoke-thread-sync: PASS");
} finally {
	rmSync(tempHome, { recursive: true, force: true });
}
