#!/usr/bin/env node
/**
 * smoke-threads.mjs — 验证 Principal 状态持久化与多 Thread 独立映射。
 */
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const tempHome = mkdtempSync(join(tmpdir(), "dsh-threads-"));
process.env.DSH_HOME = tempHome;

const {
	clearDshPrincipalState,
	clearPinnedThread,
	generateDshExternalId,
	getPinnedThread,
	labConfig,
	mbotIdentity,
	readDshPrincipalState,
	setPinnedThread,
	writeDshPrincipalState,
} = await import("../lib/lab/config.js");

try {
	assert.equal(readDshPrincipalState(), null);
	const extId = generateDshExternalId("alice");
	assert.match(extId, /^dsh:alice:[0-9a-f]{12}$/);

	writeDshPrincipalState({ externalId: extId, principalId: "p_123" });
	assert.equal(readDshPrincipalState()?.externalId, extId);
	assert.equal(labConfig().externalId, extId);
	console.log("✓ Principal 登录状态读写与 labConfig 注入 ·", extId);

	clearDshPrincipalState();
	assert.equal(readDshPrincipalState(), null);
	assert.equal(labConfig().externalId, "");
	console.log("✓ /logout 清空显式 Principal 恢复本机默认");

	setPinnedThread("sess-a", "t_alpha", { ownerRef: "p_123" });
	setPinnedThread("sess-b", "t_beta", { ownerRef: "p_123" });
	assert.equal(getPinnedThread("sess-a"), "t_alpha");
	assert.equal(getPinnedThread("sess-b"), "t_beta");
	assert.equal(mbotIdentity("sess-a", labConfig()).pinnedThreadId, "t_alpha");
	assert.notEqual(
		mbotIdentity("sess-a", labConfig()).threadTitle,
		mbotIdentity("sess-b", labConfig()).threadTitle,
	);
	clearPinnedThread("sess-a");
	assert.equal(getPinnedThread("sess-a"), "");
	console.log("✓ 多 DSH 窗口 ↔ 多 Thread 独立绑定与切换");

	console.log("\n全部通过");
} finally {
	rmSync(tempHome, { recursive: true, force: true });
}
