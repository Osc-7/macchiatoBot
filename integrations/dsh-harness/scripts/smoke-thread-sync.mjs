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
	assert.equal(extractRemotePath({ resolved_path: "/Users/osc7", requested_path: "~" }), "/Users/osc7");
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

	/* 9. cron_result notice events synthesize a compact user trigger so DSH bumps lastPromptAt */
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
		],
		{ startSeq: 0, startTurn: 1 },
	);
	const cronUsers = cronEvents.filter((e) => e.type === "user/message");
	const cronAssistants = cronEvents.filter((e) => e.type === "assistant/message");
	assert.equal(cronUsers.length, 2);
	assert.equal(cronUsers[0].data.source.kind, "user");
	assert.equal(cronUsers[0].data.content[0].text, "[定时任务] morning_update");
	assert.equal(cronUsers[1].data.content[0].text, "[定时任务] daily_memory_sync（失败）");
	assert.equal(cronAssistants[0].data.message.content[0].text, "今日日程：10:00 组会");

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

	console.log("smoke-thread-sync: PASS");
} finally {
	rmSync(tempHome, { recursive: true, force: true });
}
