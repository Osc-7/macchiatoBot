#!/usr/bin/env node
/**
 * smoke-deliverables.mjs — 离线验证交付卡片事件与前端行内路径点击预览：
 *   1. `lib/lab/deliverables.js`：本地附件、外链回退、远程 `macchiato_remote_media_*` sha1/basename 还原、去重；
 *   2. 真实 `@deepseek-ai/dsh-session`：`deliverables/presented` 落库与 `presented.seq < assistant/message.seq` 不变式；
 *   3. 真实 `@deepseek-ai/cordis` 严格 `inject` 上下文：加载真实 `lib/client.js`，验证双加载顺序（`ui-deliverables` 在前/在后）、
 *      行内交付路径走 `owner.openFile` 而非宿主机 `/api/present.open`、`write_file`/`modify_file` 追踪、相对/绝对去重复用同一标签、
 *      `:line` / `#L123` 行号跳转、以及非路径代码片段零误报。
 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

import {
	extractAttachToolPaths,
	isRemoteMediaCachePath,
	partitionReplyAttachments,
} from "../lib/lab/deliverables.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, "..");
const DSH_MODULES = "/home/ubuntu/.npm-global/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai";

/* ── 1. Pure helper tests ── */
{
	assert.deepEqual(
		extractAttachToolPaths("attach_image_to_reply", JSON.stringify({ image_path: "out/shot.png" })),
		["out/shot.png"],
	);
	assert.deepEqual(
		extractAttachToolPaths("attach_image_to_reply", JSON.stringify({ image_url: "https://example.com/a.png" })),
		[],
	);
	assert.deepEqual(
		extractAttachToolPaths("attach_file_to_reply", JSON.stringify({ file_path: ".macchiato/scratch/a.svg" })),
		[".macchiato/scratch/a.svg"],
	);
	assert.deepEqual(
		extractAttachToolPaths("attach_media", JSON.stringify({ path: "a.png", paths: ["b.svg", "a.png", "https://x.test/c.png"] })),
		["a.png", "b.svg"],
	);
	assert.deepEqual(extractAttachToolPaths("read_file", JSON.stringify({ path: "a.py" })), []);

	assert.equal(isRemoteMediaCachePath("/tmp/macchiato_remote_media_1000/sess1/shot-abcdef0123.png"), true);
	assert.equal(isRemoteMediaCachePath("/data/test/remote_media/sess1/file.pdf"), true);
	assert.equal(isRemoteMediaCachePath("/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png"), false);
	assert.equal(isRemoteMediaCachePath("/custom/cache/s1/a.png", "/custom/cache"), true);

	/* Local Principal attachments + dedupe + URL fallback */
	const local = partitionReplyAttachments([
		{
			type: "file",
			file_name: "bicycle-riding-pelican.svg",
			path: "/home/m_principal_bf3212b1/.macchiato/scratch/bicycle-riding-pelican.svg",
		},
		{
			type: "image",
			path: "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png",
		},
		{
			type: "image",
			path: "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png",
		},
		{
			type: "file",
			file_name: "alias-name.svg",
			path: "/home/m_principal_bf3212b1/.macchiato/scratch/raw.svg",
		},
		{
			type: "image",
			url: "https://example.com/pic.png",
			file_name: "Remote [Pic]",
		},
	]);
	assert.deepEqual(local.presented, [
		{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/bicycle-riding-pelican.svg" },
		{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png" },
		{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/raw.svg", description: "alias-name.svg" },
	]);
	assert.deepEqual(local.fallbackLines, ["- [Remote \\[Pic\\]](https://example.com/pic.png)"]);

	/* Remote blob cache paths with duplicate basenames resolved via exact sha1-10 digest */
	const d1 = createHash("sha1").update("p0000/eval/video.mp4").digest("hex").slice(0, 10);
	const d2 = createHash("sha1").update("p0383/eval/video.mp4").digest("hex").slice(0, 10);
	const remote = partitionReplyAttachments(
		[
			{
				type: "file",
				file_name: "video.mp4",
				path: `/tmp/macchiato_remote_media_1000/s1/video-${d2}.mp4`,
			},
			{
				type: "file",
				file_name: "video.mp4",
				path: `/tmp/macchiato_remote_media_1000/s1/video-${d1}.mp4`,
			},
			{
				type: "file",
				file_name: "notes.txt",
				content_base64: "aGVsbG8=",
			},
			{
				type: "file",
				file_name: "orphan.bin",
				path: "/tmp/macchiato_remote_media_1000/s1/orphan-0123456789.bin",
			},
		],
		{ requestedPaths: ["p0000/eval/video.mp4", "p0383/eval/video.mp4", "docs/notes.txt"] },
	);
	assert.deepEqual(remote.presented, [
		{ path: "p0383/eval/video.mp4" },
		{ path: "p0000/eval/video.mp4" },
		{ path: "docs/notes.txt" },
	]);
	/* Unmatched internal cloud cache path is NOT exposed as a workspace deliverable */
	assert.deepEqual(remote.fallbackLines, ["- [file] orphan.bin"]);
}
console.log("ok: deliverables helper");

const { Context } = await import(`${DSH_MODULES}/cordis/lib/index.js`);

/* ── 2. Real @deepseek-ai/dsh-session durable log check ── */
{
	const { SessionStore, adoptSessionEvent } = await import(`${DSH_MODULES}/dsh-session/lib/index.js`);
	const { createAssistantMessage } = await import(`${DSH_MODULES}/dsh-llm/lib/index.js`);
	const sessCtx = new Context();
	const store = new SessionStore(sessCtx);
	const session = store.create("session-deliv-test", { meta: { cwd: "/home/ubuntu" } });
	session.append("turn/start", { turn: 1 });
	const presentedEv = session.append("deliverables/presented", {
		turn: 1,
		callId: "mbot-deliver-1-1",
		files: [
			{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/bicycle-riding-pelican.svg" },
			{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png" },
		],
	});
	const msgEv = session.append(
		"assistant/message",
		{
			turn: 1,
			step: 1,
			message: createAssistantMessage({
				content: [{ type: "text", text: "done" }],
				source: { provider: "mbot", model: "test" },
			}),
		},
		{ surfaceOp: "append" },
	);
	session.append("turn/end", { turn: 1, reason: { kind: "completed" } });
	assert.ok(presentedEv.seq < msgEv.seq, `expected presented.seq (${presentedEv.seq}) < msg.seq (${msgEv.seq})`);
	if (typeof adoptSessionEvent === "function") {
		const adopted = adoptSessionEvent(JSON.parse(JSON.stringify(presentedEv)));
		assert.equal(adopted.type, "deliverables/presented");
		assert.equal(adopted.data.files.length, 2);
	}
	/* Also confirm surfaceOp is rejected on deliverables/presented (so omitting it is mandatory) */
	assert.throws(() =>
		session.append(
			"deliverables/presented",
			{ turn: 2, callId: "bad", files: [{ path: "a.svg" }] },
			{ surfaceOp: "append" },
		),
	);
}
console.log("ok: real dsh-session deliverables/presented append & ordering");

/* ── 3. Load real lib/client.js into strict @deepseek-ai/cordis Context ── */
function loadClientPlugin(initialStorage = {}) {
	const src = readFileSync(join(ROOT, "lib/client.js"), "utf8");
	let captured = null;
	const noop = () => {};
	const storageMap = new Map(Object.entries(initialStorage));
	const fakeEl = () => ({
		style: {},
		dataset: {},
		children: [],
		isConnected: false,
		setAttribute: noop,
		removeAttribute: noop,
		getAttribute: () => null,
		appendChild: noop,
		remove: noop,
		closest: () => null,
		querySelector: () => null,
	});
	const sandbox = {
		console,
		URL,
		URLSearchParams,
		queueMicrotask,
		requestAnimationFrame: () => 0,
		setInterval: () => ({ unref: noop }),
		clearInterval: noop,
		MutationObserver: class {
			observe() {}
			disconnect() {}
		},
		location: { pathname: "/" },
		fetch: async () => ({ ok: false }),
		localStorage: {
			_m: storageMap,
			getItem(k) {
				return this._m.get(k) ?? null;
			},
			setItem(k, v) {
				this._m.set(k, String(v));
			},
		},
		document: {
			title: "",
			head: fakeEl(),
			body: { ...fakeEl(), classList: { add: noop, remove: noop, toggle: noop, contains: () => false } },
			documentElement: fakeEl(),
			getElementById: () => null,
			querySelector: () => null,
			querySelectorAll: () => [],
			createElement: fakeEl,
			addEventListener: noop,
			removeEventListener: noop,
		},
		window: null,
	};
	sandbox.window = {
		matchMedia: () => ({ matches: false, addEventListener: noop }),
		__ModuleLoader__: {
			load(entry) {
				captured = entry;
			},
		},
	};
	vm.runInNewContext(src, sandbox, { filename: "lib/client.js" });
	assert.ok(captured, "client.js did not call __ModuleLoader__.load");
	const plugin = captured.factory((id) => {
		if (id === "react") return {};
		if (id === "react/jsx-runtime") return { jsx: noop, jsxs: noop };
		throw new Error(`unexpected require(${id})`);
	});
	plugin._storage = storageMap;
	return plugin;
}

for (const order of ["deliv-first", "lab-first"]) {
	const plugin = loadClientPlugin();
	const root = new Context();
	const registeredEventDefs = [];
	let origCalls = 0;

	root.provide("slots", {
		inject: (_name, fn) => fn(),
		register: () => () => {},
	});
	root.provide("sessions", {
		list: { getSnapshot: () => ({ current: "session-test" }), subscribe: () => () => {} },
	});
	root.provide("uiConversation", {
		events: {
			register(def) {
				registeredEventDefs.push(def);
				return () => {};
			},
		},
	});

	const mountDeliv = () =>
		root.plugin({
			name: "ui-deliverables",
			apply(ctx) {
				ctx.provide("chatFileMentions", {
					forClosing() {
						origCalls += 1;
						return { resolve: () => ({ open: () => { throw new Error("must not call host desktop opener"); }, label: "host", title: "host" }) };
					},
				});
			},
		});
	const mountLab = () => root.plugin({ name: "@lab/dsh-agent-mbot", ...plugin });

	if (order === "deliv-first") {
		mountDeliv();
		mountLab();
	} else {
		mountLab();
		mountDeliv();
	}
	await new Promise((r) => setTimeout(r, 25));

	const mbotDef = registeredEventDefs.find((d) => d.kind === "mbot-files");
	assert.ok(mbotDef, `${order}: mbot-files event def not registered`);

	/* Simulate turn accumulator with write_file + modify_file + failed write_file */
	let state = mbotDef.start({}, { event: { type: "turn/start", seq: 1, data: { turn: 1 } } });
	state = mbotDef.update(
		{ state },
		{
			event: {
				type: "tool/call",
				seq: 2,
				data: { turn: 1, callId: "c1", name: "write_file", arguments: JSON.stringify({ path: ".macchiato/scratch/bicycle-riding-pelican.svg", content: "<svg/>" }) },
			},
		},
	);
	state = mbotDef.update(
		{ state },
		{
			event: {
				type: "tool/result",
				seq: 3,
				surfaceOp: "append",
				data: { turn: 1, message: { source: { callId: "c1" }, content: [{ type: "text", text: "ok", isError: false }] } },
			},
		},
	);
	state = mbotDef.update(
		{ state },
		{
			event: {
				type: "tool/call",
				seq: 4,
				data: { turn: 1, callId: "c2", name: "modify_file", arguments: JSON.stringify({ path: "src/attendance.py" }) },
			},
		},
	);
	state = mbotDef.update(
		{ state },
		{
			event: {
				type: "tool/result",
				seq: 5,
				surfaceOp: "append",
				data: { turn: 1, message: { source: { callId: "c2" }, content: [{ type: "text", text: "ok", isError: false }] } },
			},
		},
	);
	state = mbotDef.update(
		{ state },
		{
			event: {
				type: "tool/call",
				seq: 6,
				data: { turn: 1, callId: "c3", name: "write_file", arguments: JSON.stringify({ path: "failed/bad.py" }) },
			},
		},
	);
	state = mbotDef.update(
		{ state },
		{
			event: {
				type: "tool/result",
				seq: 7,
				surfaceOp: "append",
				data: { turn: 1, message: { source: { callId: "c3" }, content: [{ type: "text", text: "err", isError: true }] } },
			},
		},
	);
	const locData = mbotDef.buildLocationData({ state }, "turn", null);
	assert.equal(locData.value.paths.length, 2);

	const opened = [];
	const turnData = new Map([
		[
			"deliverables",
			{
				presented: [
					{ seq: 8, index: 0, path: "/home/m_principal_bf3212b1/.macchiato/scratch/bicycle-riding-pelican.svg" },
					{ seq: 8, index: 1, path: "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png" },
					{ seq: 8, index: 2, path: "my docs/final report.pdf" },
					{ seq: 8, index: 3, path: "a/dup.mp4" },
					{ seq: 8, index: 4, path: "b/dup.mp4" },
				],
				produced: [],
			},
		],
		["mbot-files", locData.value],
	]);
	const owner = {
		seq: 9,
		turn: { data: turnData },
		openFile: (path, options) => opened.push({ path, options }),
	};

	const svc = root.get("chatFileMentions");
	const resolver = svc.forClosing(owner, "session-test");
	assert.ok(resolver, `${order}: expected resolver`);
	assert.equal(origCalls, 0, `${order}: must bypass desktop opener wrapper`);

	/* Relative prose path dedupes to the exact absolute presented path (reuses sidebar tab!) */
	const r1 = resolver.resolve(".macchiato/scratch/bicycle-riding-pelican.svg");
	assert.ok(r1);
	r1.open();
	/* Unique basename works even though both write_file (relative) & presented (absolute) ran */
	const r2 = resolver.resolve("bicycle-riding-pelican.svg");
	assert.ok(r2);
	r2.open();
	/* Unique basename from modify_file */
	const r3 = resolver.resolve("attendance.py:42");
	assert.ok(r3);
	r3.open();
	/* Presented file with spaces in name */
	const r4 = resolver.resolve("my docs/final report.pdf");
	assert.ok(r4);
	r4.open();
	/* Ambiguous basename stays inert */
	assert.equal(resolver.resolve("dup.mp4"), undefined);
	/* Failed write_file basename stays inert */
	assert.equal(resolver.resolve("bad.py"), undefined);

	assert.deepEqual(
		opened.map((item) => ({ path: item.path, line: item.options?.line })),
		[
			{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/bicycle-riding-pelican.svg", line: undefined },
			{ path: "/home/m_principal_bf3212b1/.macchiato/scratch/bicycle-riding-pelican.svg", line: undefined },
			{ path: "src/attendance.py", line: 42 },
			{ path: "my docs/final report.pdf", line: undefined },
		],
	);

	/* Historical / mirrored turn (empty turn data): heuristic inline file paths */
	const histOpened = [];
	const histResolver = svc.forClosing(
		{ seq: 2, turn: { data: new Map() }, openFile: (path, options) => histOpened.push({ path, options }) },
		"session-hist",
	);
	const mustMatch = [
		[".macchiato/scratch/bicycle-riding-pelican.svg", ".macchiato/scratch/bicycle-riding-pelican.svg", undefined],
		["/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png", "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png", undefined],
		["/Users/osc7/Codes/app/main.py:88:4", "/Users/osc7/Codes/app/main.py", 88],
		["src/system/automation/endpoint.py#L120-L140", "src/system/automation/endpoint.py", 120],
		["./scripts/build.sh", "scripts/build.sh", undefined],
		["deploy/Dockerfile", "deploy/Dockerfile", undefined],
		["config/.env.example", "config/.env.example", undefined],
		["/home/u/中文目录/图表.svg", "/home/u/中文目录/图表.svg", undefined],
	];
	for (const [token, expectedPath, expectedLine] of mustMatch) {
		const hit = histResolver.resolve(token);
		assert.ok(hit, `${order}: expected heuristic match for ${token}`);
		hit.open();
		const last = histOpened[histOpened.length - 1];
		assert.equal(last.path, expectedPath, `path mismatch for ${token}`);
		assert.equal(last.options?.line, expectedLine, `line mismatch for ${token}`);
	}

	const mustReject = [
		"",
		"pelican_shot.png",
		"ctx.sessions",
		"/api/present.open",
		"/api/file",
		"/mbot-auth/workspace-root",
		"image/svg+xml",
		"image/png",
		"application/json",
		"HTTP/1.1",
		"2026/12/05",
		"opencode/oc_deepseek_v41_flash",
		"@deepseek-ai/dsh-client-ui-chat",
		"deliverables/presented",
		"https://example.com/a/b.png",
		"dsh-resource://file/session/s1/a.py",
		"github.com/org/repo/blob/main/a.py",
		"localhost:8080/app/index.html",
		"python3 scripts/run.py",
		"src/*.py",
		"../secret/keys.env",
		"src/utils/",
		"~/Documents/report.pdf",
		"//cdn.example.com/a.js",
		"--config=a/b.yaml",
	];
	for (const token of mustReject) {
		assert.equal(histResolver.resolve(token), undefined, `${order}: false positive on ${JSON.stringify(token)}`);
	}
	console.log(`ok: strict Cordis client.js (${order})`);
}

/* ── 4. Option A default-session navigation & flat view sort reset ── */
{
	/* Clears frozen __flat_session_order__ when orderBy === "updated" */
	const pUpdated = loadClientPlugin({
		"dsh.workspace.view.v5": JSON.stringify({
			groupBy: "flat",
			orderBy: "updated",
			groupExpansion: {},
			sessionOrderByAccount: { __flat_session_order__: ["s-cli", "s-feishu"], "ws-1": ["s-cli"] },
			sessionUpdatedAtByAccount: { __flat_session_order__: { "s-cli": 100 } },
		}),
	});
	const savedUpdated = JSON.parse(pUpdated._storage.get("dsh.workspace.view.v5"));
	assert.equal(savedUpdated.groupBy, "flat");
	assert.equal(savedUpdated.orderBy, "updated");
	assert.equal("__flat_session_order__" in savedUpdated.sessionOrderByAccount, false);
	assert.equal("__flat_session_order__" in savedUpdated.sessionUpdatedAtByAccount, false);
	assert.deepEqual(savedUpdated.sessionOrderByAccount["ws-1"], ["s-cli"]);

	/* Preserves manual drag order when user explicitly chose orderBy === "manual" */
	const pManual = loadClientPlugin({
		"dsh.workspace.view.v5": JSON.stringify({
			groupBy: "flat",
			orderBy: "manual",
			groupExpansion: {},
			sessionOrderByAccount: { __flat_session_order__: ["s-cli", "s-feishu"] },
			sessionUpdatedAtByAccount: {},
		}),
	});
	const savedManual = JSON.parse(pManual._storage.get("dsh.workspace.view.v5"));
	assert.equal(savedManual.orderBy, "manual");
	assert.deepEqual(savedManual.sessionOrderByAccount.__flat_session_order__, ["s-cli", "s-feishu"]);

	/* Option A: auto connectWorkspace opens newest real session; explicit openWorkspace creates blank */
	const { Service } = await import(`${DSH_MODULES}/cordis/lib/index.js`);
	const sessionsSnap = {
		current: undefined,
		ids: ["s-blank", "s-latched-ubuntu", "s-archived", "s-sub", "s-old", "s-newest"],
		byId: {
			"s-blank": { id: "s-blank", blank: true, updatedAt: 9999 },
			"s-latched-ubuntu": {
				id: "s-latched-ubuntu",
				blank: false,
				updatedAt: 9998,
				projectionValues: { sessionListMetadata: { blank: true } },
			},
			"s-archived": { id: "s-archived", blank: false, title: "Archived", updatedAt: 9997 },
			"s-sub": { id: "s-sub", blank: false, origin: "subagent", title: "Sub", updatedAt: 9996 },
			"s-old": { id: "s-old", blank: false, title: "CLI", updatedAt: 1000 },
			"s-newest": { id: "s-newest", blank: false, title: "模型身份与玛奇朵", updatedAt: 5000 },
		},
	};
	const workspacesSnap = { archivedSessionIds: ["s-archived"] };
	let createdCount = 0;
	class FakeUiWorkspace extends Service {
		constructor(ctx) {
			super(ctx, "uiWorkspace");
			this.sessions = { list: { getSnapshot: () => sessionsSnap, subscribe: () => () => {} } };
			this.workspaces = { list: { getSnapshot: () => workspacesSnap, subscribe: () => () => {} } };
		}
		async connectWorkspace() {
			createdCount += 1;
			return `s-new-draft-${createdCount}`;
		}
		async openWorkspace(workspaceId) {
			return this.connectWorkspace(workspaceId);
		}
	}
	const navRoot = new Context();
	navRoot.provide("slots", { inject: (_n, fn) => fn(), register: () => () => {} });
	navRoot.provide("sessions", { list: { getSnapshot: () => sessionsSnap, subscribe: () => () => {} } });
	let rawUiWs;
	navRoot.plugin({ name: "ui-ws", apply(ctx) { rawUiWs = new FakeUiWorkspace(ctx); } });
	navRoot.plugin({ name: "@lab/dsh-agent-mbot", ...pUpdated });
	await new Promise((r) => setTimeout(r, 25));

	assert.equal(await rawUiWs.connectWorkspace("ws-default"), "s-newest");
	assert.equal(createdCount, 0);
	assert.equal(await rawUiWs.openWorkspace("ws-default"), "s-new-draft-1");
	assert.equal(createdCount, 1);

	/* Empty account fallback: creates a blank draft when no real sessions exist */
	sessionsSnap.ids = ["s-blank"];
	assert.equal(await rawUiWs.connectWorkspace("ws-default"), "s-new-draft-2");
	assert.equal(createdCount, 2);
	console.log("ok: client.js default-session navigation & flat sort reset");
}

/* ── 5. Brand cleanup, permission command hiding, and ctx.locale overrides ── */
{
	const plugin = loadClientPlugin();
	const registeredSlots = [];
	const chatZh = {
		"chat.deepDiving": "深度求索中...",
		"message.turnProcess.separator": " · ",
		"message.retry.status": "{label}（{retry}/{maximum}） · {seconds}s",
		"message.referenceSummary": "引用会话 · {labels}",
		"message.context.recall.counts": "保留 {retained} 条 · 省略 {omitted} 条",
	};
	const convZh = { "hero.headline": "探索未至之境", "hero.preview": "预览版" };
	let publishCount = 0;
	const fakeLocale = {
		dicts: new Map([["chat", new Map([["zh", chatZh]])]]),
		snapshot: { active: "zh" },
		publish() {
			publishCount += 1;
		},
		register(ns, mapObj) {
			const m = new Map(Object.entries(mapObj));
			this.dicts.set(ns, m);
			return () => this.dicts.delete(ns);
		},
	};
	const brandRoot = new Context();
	brandRoot.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			registeredSlots.push({ opts, comp });
			return () => {};
		},
	});
	brandRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "s1" }), subscribe: () => () => {} } });
	brandRoot.provide("locale", fakeLocale);
	const fork = brandRoot.plugin({ name: "@lab/dsh-agent-mbot", ...plugin });
	await new Promise((r) => setTimeout(r, 25));

	/* Pre-registered namespace patched immediately */
	assert.equal(chatZh["chat.deepDiving"], "思考中…");
	assert.equal(chatZh["message.turnProcess.separator"], " / ");
	assert.ok(!chatZh["message.retry.status"].includes("·"));
	assert.ok(publishCount >= 1);

	/* Post-registered namespace patched through wrapped locale.register */
	fakeLocale.register("conversation", { zh: convZh });
	assert.equal(convZh["hero.headline"], "macchiato");
	assert.equal(convZh["hero.preview"], "");

	/* Permission command card hidden via official keyed slot */
	const permSlot = registeredSlots.find(
		(s) => s.opts?.name === "conversation.chat.commandview" && s.opts?.key === "permission",
	);
	assert.ok(permSlot, "expected keyed commandview slot for permission");
	assert.equal(permSlot.comp(), null);

	/* Dispose restores original locale strings */
	await fork.dispose();
	assert.equal(chatZh["chat.deepDiving"], "深度求索中...");
	assert.equal(convZh["hero.headline"], "探索未至之境");

	/* Login page uses Logo A, adaptive theme, and no middle dot / HARNESS badge */
	const { renderLoginPageHtml } = await import("../lib/web-auth.js");
	const html = renderLoginPageHtml();
	assert.ok(html.includes("<title>登录 - macchiato</title>"));
	assert.ok(!html.includes("HARNESS"));
	assert.ok(!html.includes("·"));
	assert.ok(html.includes("--logo-crema"));
	assert.ok(html.includes("prefers-color-scheme: dark"));
	console.log("ok: brand Logo A, locale overrides, permission slot cleanup, and login HTML");
}

process.exit(0);
