#!/usr/bin/env node
/**
 * 离线验证「插话发送」转发：agent.steer 包装、按 message.id 去重、续步落库/拒收放回收件箱。
 * 不依赖真实 daemon（request 注入）。
 */
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const tempHome = mkdtempSync(join(tmpdir(), "dsh-steer-"));
process.env.DSH_HOME = tempHome;

try {
	const { forwardSteer, installSteerForwarder, runningLab, settleClaimedSteers, trackRunningLab } = await import(
		"../lib/lab/steer.js"
	);

	const msg = (id, text) => ({ id, role: "user", source: { kind: "user" }, content: [{ type: "text", text }] });
	const logs = [];
	const lab = {
		turn: 3,
		closed: false,
		finished: false,
		clientId: "dsh-client-1",
		threadId: "t_main",
		config: { socket: "/nonexistent.sock" },
		log: (m) => logs.push(m),
	};

	/* 1. runningLab only returns usable lab for the same turn */
	const steered = [];
	const agent = {
		steer(message) {
			steered.push(message.id);
		},
		inbox: {
			spliced: [],
			splice(target, pos, del, items) {
				this.spliced.push({ target, pos, del, ids: items.map((m) => m.id) });
			},
		},
	};
	assert.equal(runningLab(agent), null);
	trackRunningLab(agent, lab);
	assert.equal(runningLab(agent, 3), lab);
	assert.equal(runningLab(agent, 4), null);

	/* 2. installSteerForwarder: original steer still runs, then forwards once to daemon */
	const calls = [];
	let acceptNext = true;
	const request = async (_lab, params) => {
		calls.push(params);
		return { accepted: acceptNext, reason: acceptNext ? "" : "closing" };
	};
	installSteerForwarder(agent, { request });
	installSteerForwarder(agent, { request }); // idempotent
	agent.steer(msg("m1", "不是，你回忆一下，之前不都是在daemon上跑的吗"));
	await new Promise((r) => setTimeout(r, 5));
	assert.deepEqual(steered, ["m1"]);
	assert.equal(calls.length, 1);
	assert.deepEqual(calls[0], {
		client_id: "dsh-client-1",
		text: "不是，你回忆一下，之前不都是在daemon上跑的吗",
		thread_id: "t_main",
	});

	/* 3. Claimed at next step: already-accepted m1 is NOT re-sent and gets persisted */
	const keep1 = await settleClaimedSteers(agent, lab, [msg("m1", "ignored")], { request });
	assert.deepEqual(keep1.map((m) => m.id), ["m1"]);
	assert.equal(calls.length, 1);

	/* 4. Rejected (daemon closing): put back to next-step, not persisted in this step */
	acceptNext = false;
	const keep2 = await settleClaimedSteers(agent, lab, [msg("m2", "再补一句")], { request });
	assert.deepEqual(keep2, []);
	assert.deepEqual(agent.inbox.spliced, [{ target: "next-step", pos: 0, del: 0, ids: ["m2"] }]);
	assert.ok(logs.some((l) => l.includes("改为下一回合")));

	/* 5. Finished lab: steer not forwarded (new daemon turn will carry it) */
	lab.finished = true;
	agent.steer(msg("m3", "晚到的插话"));
	await new Promise((r) => setTimeout(r, 5));
	assert.equal(calls.length, 2);
	assert.equal(runningLab(agent), null);

	/* 6. Empty/injected-only text is never forwarded; transport failure resolves false */
	const lab2 = { ...lab, finished: false, log: () => {} };
	assert.equal(await forwardSteer(lab2, msg("m4", "<system-reminder>x</system-reminder>"), { request }), false);
	assert.equal(
		await forwardSteer(lab2, msg("m5", "hi"), {
			request: async () => {
				throw new Error("ECONNREFUSED");
			},
		}),
		false,
	);

	console.log("smoke-steer: PASS");
} finally {
	rmSync(tempHome, { recursive: true, force: true });
}
