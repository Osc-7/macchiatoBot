#!/usr/bin/env node
/**
 * smoke-interactions.mjs — 验证 DSH 交互桥：
 *   1. `feishu_ask_user_notify` → `userQuestions.ask()` → `resolve_ask_user` IPC 回执（选中/自定义/跳过/取消）
 *   2. 用户上传文件（`slides.html`）与图片（`image/png`）附件提取与中转（`content_items`）
 *   3. Fork 会话（`parentDshSessionId`）自动调用 `thread_fork` 并钉住子 Thread
 */
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { handleAskUser, mapAskUserQuestions, mapUserQuestionAnswers } from "../lib/lab/ask-user.js";
import { stageDshAttachments } from "../lib/lab/attachments.js";
import { toLabEvents } from "../lib/lab/events.js";
import { authenticateDsh } from "../lib/lab/wire.js";

/* 1. events.js translates feishu_ask_user_notify */
{
	async function* fakeFrames() {
		yield {
			stream: true,
			event: "feishu_ask_user_notify",
			batch_id: "batch-42",
			payload: {
				questions: [{ id: "q1", prompt: "确认路径？", options: ["工作区", "桌面"] }],
			},
		};
		yield { stream: true, event: "final", ok: true, result: { output_text: "done" } };
	}
	const out = [];
	for await (const ev of toLabEvents(fakeFrames())) out.push(ev);
	assert.equal(out[0].type, "ask-user");
	assert.equal(out[0].batchId, "batch-42");
	assert.equal(out[0].payload.questions[0].prompt, "确认路径？");
}

/* 2. mapAskUserQuestions + mapUserQuestionAnswers + handleAskUser */
{
	const payload = {
		questions: [
			{ id: "q1", prompt: "用哪版 slides？", options: ["现版", "重排"] },
			{ id: "q2", prompt: "补充要求？", options: ["简洁", "详细"] },
			{ id: "q3", prompt: "语言？", options: ["中文", "英文"] },
		],
	};
	const mapped = mapAskUserQuestions(payload);
	assert.equal(mapped.length, 3);
	assert.deepEqual(mapped[0].options, [{ label: "现版" }, { label: "重排" }]);

	const answers = mapUserQuestionAnswers(payload, {
		answers: [
			{ id: "q1", selected: ["重排"] },
			{ id: "q2", selected: [], custom: "覆盖 WF 和 MBD" },
			{ id: "q3", selected: [] },
		],
	});
	assert.deepEqual(answers, [
		{ question_id: "q1", selected_option: "重排" },
		{ question_id: "q2", custom_text: "覆盖 WF 和 MBD" },
		{ question_id: "q3", custom_text: "(用户跳过此题)" },
	]);

	const ipcCalls = [];
	const mockLink = {
		async request(method, params) {
			ipcCalls.push({ method, params });
			return { ok: true };
		},
		close() {},
	};
	const mockAgent = {
		ctx: {
			reflect: {
				get(name) {
					if (name === "userQuestions") {
						return {
							async ask({ questions }) {
								assert.equal(questions.length, 3);
								return {
									answers: [
										{ id: "q1", selected: ["现版"] },
										{ id: "q2", selected: [], custom: "只要 5 页" },
										{ id: "q3", selected: ["英文"] },
									],
								};
							},
						};
					}
					return undefined;
				},
			},
		},
	};
	await handleAskUser({
		agent: mockAgent,
		batchId: "batch-99",
		payload,
		openLink: async () => mockLink,
	});
	const resolveCall = ipcCalls.find((c) => c.method === "resolve_ask_user");
	assert.ok(resolveCall, "expected resolve_ask_user IPC call");
	assert.equal(resolveCall.params.batch_id, "batch-99");
	assert.deepEqual(resolveCall.params.answers, [
		{ question_id: "q1", selected_option: "现版" },
		{ question_id: "q2", custom_text: "只要 5 页" },
		{ question_id: "q3", selected_option: "英文" },
	]);

	/* Cancelled dialog still unblocks daemon */
	ipcCalls.length = 0;
	const cancelAgent = {
		ctx: {
			userQuestions: {
				async ask() {
					const err = new Error("cancelled");
					err.code = "ASK_CANCELLED";
					throw err;
				},
			},
		},
	};
	await handleAskUser({
		agent: cancelAgent,
		batchId: "batch-cancel",
		payload,
		openLink: async () => mockLink,
	});
	const cancelCall = ipcCalls.find((c) => c.method === "resolve_ask_user");
	assert.ok(cancelCall);
	assert.equal(cancelCall.params.answers[0].custom_text, "(用户取消了提问)");
}

/* 3. stageDshAttachments for file + image blocks */
{
	const dir = mkdtempSync(join(tmpdir(), "dsh-att-test-"));
	try {
		const srcHtml = join(dir, "orig_slides.html");
		writeFileSync(srcHtml, "<html><body><h1>Deck</h1></body></html>", "utf8");
		const pngBytes = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
		const stageRoot = join(dir, "stage");

		const agent = {
			ctx: {
				attachments: {
					fileHostPath(ref) {
						return ref.attachmentId === "att-html-1" ? srcHtml : undefined;
					},
					imageHostPath() {
						return undefined;
					},
					async readImage(ref) {
						return { ref, data: pngBytes };
					},
				},
			},
		};
		const messages = [
			{
				role: "user",
				source: { kind: "user" },
				content: [
					{ type: "file", attachment: { attachmentId: "att-html-1", name: "slides.html", bytes: 39 } },
					{
						type: "image",
						attachment: {
							attachmentId: "att-img-1",
							mediaType: "image/png",
							name: "shot.png",
							bytes: pngBytes.length,
						},
					},
					{ type: "text", text: "帮我改一下 slides" },
				],
			},
		];

		const { contentItems, labels } = await stageDshAttachments({
			agent,
			messages,
			sessionId: "session-demo-1",
			stageRoot,
		});
		assert.deepEqual(labels, ["slides.html", "shot.png"]);
		assert.equal(contentItems.length, 2);
		assert.equal(contentItems[0].type, "user_file");
		assert.equal(contentItems[0].mime_type, "text/html");
		assert.equal(contentItems[0].stage_to_workspace, true);
		assert.equal(readFileSync(contentItems[0].path, "utf8"), "<html><body><h1>Deck</h1></body></html>");
		assert.equal(statSync(contentItems[0].path).mode & 0o777, 0o644);
		assert.equal(contentItems[1].type, "media_ref");
		assert.equal(contentItems[1].media_type, "image");
		assert.deepEqual(readFileSync(contentItems[1].path), pngBytes);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
}

/* 4. authenticateDsh forks daemon Thread when parentDshSessionId is set */
{
	const dshHome = mkdtempSync(join(tmpdir(), "dsh-fork-home-"));
	const prevHome = process.env.DSH_HOME;
	process.env.DSH_HOME = dshHome;
	try {
		const calls = [];
		const link = {
			async request(method, params) {
				calls.push({ method, params });
				if (method === "hello") return { ok: true };
				if (method === "thread_login") return { owner_ref: "p_test", active_thread_id: "t_parent" };
				if (method === "thread_new") return { thread_id: "t_parent" };
				if (method === "thread_list") return { threads: [{ thread_id: "t_parent", title: "parent" }] };
				if (method === "thread_fork") return { thread_id: "t_child", parent_thread_id: params.source_thread_id };
				if (method === "thread_switch") return { thread_id: params.thread_id };
				return {};
			},
		};
		const cfg = { owner: "dsh", channelToken: "tok", hostId: "local", externalId: "" };
		/* Seed parent session pin */
		const parentAuth = await authenticateDsh(link, {
			clientId: "dsh:s-parent",
			config: cfg,
			dshSessionId: "s-parent",
			threadTitle: "dsh-parent",
			ensureThread: true,
		});
		assert.equal(parentAuth.threadId, "t_parent");

		/* Now authenticate forked child session */
		const childAuth = await authenticateDsh(link, {
			clientId: "dsh:s-child",
			config: cfg,
			dshSessionId: "s-child",
			parentDshSessionId: "s-parent",
			threadTitle: "dsh-child",
			displayTitle: "Child Fork",
			ensureThread: true,
		});
		assert.equal(childAuth.threadId, "t_child");
		const forkCall = calls.find((c) => c.method === "thread_fork");
		assert.ok(forkCall, "expected thread_fork IPC call");
		assert.equal(forkCall.params.source_thread_id, "t_parent");
		assert.equal(forkCall.params.title, "Child Fork");

		/* 5. authenticateDsh with dshSessionId + ensureThread=false must NOT leak Main Thread active_thread_id */
		const draftAuth = await authenticateDsh(link, {
			clientId: "dsh:s-blank:fs-probe",
			config: cfg,
			dshSessionId: "s-blank",
			threadTitle: "dsh-blank",
			ensureThread: false,
		});
		assert.equal(draftAuth.ownerRef, "p_test");
		assert.equal(draftAuth.threadId, "");
		assert.equal(draftAuth.kernelSessionId, "");

		/* Without dshSessionId, ensureThread=false keeps endpoint active_thread_id for background sync callers */
		const syncAuth = await authenticateDsh(link, {
			clientId: "dsh:sync",
			config: cfg,
			ensureThread: false,
		});
		assert.equal(syncAuth.ownerRef, "p_test");
		assert.equal(syncAuth.threadId, "t_parent");
		assert.equal(syncAuth.kernelSessionId, "thread:p_test:t_parent");
	} finally {
		if (prevHome === undefined) delete process.env.DSH_HOME;
		else process.env.DSH_HOME = prevHome;
		rmSync(dshHome, { recursive: true, force: true });
	}
}

console.log("smoke-interactions: ALL PASSED");
