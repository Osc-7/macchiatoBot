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
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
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
const DSH_MODULES = process.env.DSH_MODULES || join(homedir(), ".npm-global/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai");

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
function loadClientPlugin(
	initialStorage = {},
	{ fetchImpl = null, rows = [], userFlows = [], useStateImpl = null, markdownText = null, componentClass = null } = {},
) {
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
		hasAttribute: () => false,
		getAttribute: () => null,
		appendChild: noop,
		remove: noop,
		closest: () => null,
		querySelector: () => null,
		addEventListener: noop,
		removeEventListener: noop,
	});
	const sandbox = {
		console,
		URL,
		URLSearchParams,
		queueMicrotask,
		setTimeout,
		clearTimeout,
		requestAnimationFrame: () => 0,
		setInterval: () => ({ unref: noop }),
		clearInterval: noop,
		MutationObserver: class {
			observe() {}
			disconnect() {}
		},
		location: { pathname: "/" },
		fetch: fetchImpl || (async () => ({ ok: false })),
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
			querySelectorAll: (sel) => {
				if (sel === '[class*="_sessionRow"]') return rows;
				if (sel === '[data-chat-flow-kind="user"]') return userFlows;
				return [];
			},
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
		if (id === "react") {
			return {
				...(componentClass ? { Component: componentClass } : {}),
				Fragment: Symbol.for("react.fragment"),
				useState: useStateImpl || ((init) => [typeof init === "function" ? init() : init, noop]),
				useMemo: (fn) => fn(),
				useRef: (init) => ({ current: init }),
				useEffect: noop,
			};
		}
		if (id === "react/jsx-runtime") {
			const make = (type, props) => ({ type, props });
			return { jsx: make, jsxs: make };
		}
		if (id === "@deepseek-ai/dsh-client-ui-primitives" && markdownText) {
			return { MarkdownText: markdownText };
		}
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

	/* Relative prose path & home-relative prose path both dedupe to the exact absolute presented path (reuses sidebar tab!) */
	const r1 = resolver.resolve(".macchiato/scratch/bicycle-riding-pelican.svg");
	assert.ok(r1);
	r1.open();
	const r1Home = resolver.resolve("~/.macchiato/scratch/bicycle-riding-pelican.svg");
	assert.ok(r1Home);
	r1Home.open();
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
		["~/.macchiato/scratch/draft_notes.md", "~/.macchiato/scratch/draft_notes.md", undefined],
		["~/Documents/report.pdf#L12", "~/Documents/report.pdf", 12],
		["~/./notes/todo.md:7", "~/notes/todo.md", 7],
		["/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png", "/home/m_principal_bf3212b1/.macchiato/scratch/pelican_shot.png", undefined],
		["/Users/alice/Codes/app/main.py:88:4", "/Users/alice/Codes/app/main.py", 88],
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
		"~",
		"~/",
		"~/../secret/keys.env",
		"~otheruser/Documents/report.pdf",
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

/* ── 6. Compact purpose-first tool-call card & slot registration ── */
{
	const plugin = loadClientPlugin();
	const registeredSlots = [];
	const toolRoot = new Context();
	toolRoot.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			registeredSlots.push({ opts, comp });
			return () => {};
		},
	});
	toolRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "s1" }), subscribe: () => () => {} } });
	toolRoot.plugin({ name: "@lab/dsh-agent-mbot", ...plugin });
	await new Promise((r) => setTimeout(r, 25));

	const toolSlot = registeredSlots.find(
		(s) => s.opts?.name === "conversation.chat.node" && s.opts?.key === "tool-call",
	);
	assert.ok(toolSlot, "expected conversation.chat.node key=tool-call registration");
	assert.equal(toolSlot.opts?.children?.["tool.call.toolview"]?.kind, "keyed");

	const derive = plugin._deriveMbotToolModel;
	const expand = plugin._buildExpandedSections;
	assert.equal(typeof derive, "function");
	assert.equal(typeof expand, "function");

	/* Settled bash with purpose + raw multiline command */
	const bashModel = derive("bash", {
		kind: "tool-result",
		callId: "c-bash",
		call: {
			name: "bash",
			argsRaw: JSON.stringify({ command: "echo hi\nls -la", purpose: "检查当前目录文件", timeout: 90 }),
		},
		content: [{ type: "text", text: "hi\ntotal 4" }],
		isError: false,
		subCalls: [],
	});
	assert.equal(bashModel.state, "ok");
	assert.equal(bashModel.headline, "检查当前目录文件");
	assert.equal(bashModel.displayTool, "bash");
	assert.equal(bashModel.showBadge, true);
	assert.equal(bashModel.meta, "timeout 90s");
	const bashSecs = expand(bashModel);
	assert.deepEqual(
		Array.from(bashSecs, (s) => s.label),
		["目的", "命令", "输出"],
	);
	assert.equal(bashSecs[1].text, "echo hi\nls -la");

	/* Mid-stream incomplete JSON extracts partial purpose cleanly */
	const streaming = derive("bash", {
		callId: "c-stream",
		name: "bash",
		argsRaw: '{"command":"python3 a.py","purpose":"对比两次 unknown 的记录',
		subCalls: [],
	});
	assert.equal(streaming.state, "running");
	assert.equal(streaming.headline, "对比两次 unknown 的记录");
	assert.equal(streaming.displayTool, "bash");

	/* call_tool unwraps inner tool name & omits duplicate purpose in args */
	const wrapped = derive("call_tool", {
		kind: "tool-result",
		callId: "c-wrap",
		call: {
			name: "call_tool",
			argsRaw: JSON.stringify({
				name: "chat_search",
				arguments: { query: "中国移动 JD", top_k: 5 },
				purpose: "找回 12-05 讨论的 JD 原文",
			}),
		},
		content: [{ type: "text", text: '{"hits": 2}' }],
		isError: false,
		subCalls: [],
	});
	assert.equal(wrapped.wrappedViaCallTool, true);
	assert.equal(wrapped.displayTool, "chat_search");
	assert.equal(wrapped.headline, "找回 12-05 讨论的 JD 原文");
	const wrappedSecs = expand(wrapped);
	assert.equal(wrappedSecs[0].label, "目的");
	assert.equal(wrappedSecs[1].label, "参数");
	assert.ok(!wrappedSecs[1].text.includes('"purpose"'));
	assert.ok(wrappedSecs[1].text.includes("中国移动 JD"));

	/* MCP tool name shortening */
	const mcp = derive("mcp__google-workspace__search_gmail_messages", {
		callId: "c-mcp",
		name: "mcp__google-workspace__search_gmail_messages",
		argsRaw: JSON.stringify({ query: "invoice", purpose: "检索最新账单邮件" }),
		subCalls: [],
	});
	assert.equal(mcp.displayTool, "google-workspace/search_gmail_messages");
	assert.equal(mcp.headline, "检索最新账单邮件");

	/* read_file decodes content & provides openablePath */
	const readM = derive("read_file", {
		kind: "tool-result",
		callId: "c-read",
		call: {
			name: "read_file",
			argsRaw: JSON.stringify({ path: "/home/m_principal_bf3212b1/notes/a.md", purpose: "核对实验记录" }),
		},
		content: [{ type: "text", text: JSON.stringify({ path: "/home/m_principal_bf3212b1/notes/a.md", content: "# H1\nline2" }) }],
		isError: false,
		subCalls: [],
	});
	assert.equal(readM.openablePath, "/home/m_principal_bf3212b1/notes/a.md");
	const readSecs = expand(readM);
	assert.equal(readSecs.find((s) => s.label === "文件内容")?.text, "# H1\nline2");

	/* modify_file renders before/after cleanly */
	const modM = derive("modify_file", {
		kind: "tool-result",
		callId: "c-mod",
		call: {
			name: "modify_file",
			argsRaw: JSON.stringify({ path: "src/a.py", mode: "search_replace", old_text: "a=1", new_text: "a=2", purpose: "更新默认值" }),
		},
		content: [{ type: "text", text: '{"ok":true}' }],
		isError: false,
		subCalls: [],
	});
	assert.deepEqual(
		Array.from(expand(modM), (s) => s.label),
		["目的", "参数", "替换前", "替换后", "输出"],
	);

	/* Legacy call without purpose falls back cleanly to query/path; error/stopped states tracked */
	const legacy = derive("web_search", {
		kind: "tool-result",
		callId: "c-leg",
		call: { name: "web_search", argsRaw: JSON.stringify({ query: "Wan DiT KV cache" }) },
		content: [{ type: "text", text: "network timeout" }],
		isError: true,
		subCalls: [],
	});
	assert.equal(legacy.state, "error");
	assert.equal(legacy.headline, "network timeout");
	assert.ok(!legacy.headline.includes("·"));

	const stopped = derive("bash", {
		kind: "tool-result",
		callId: "c-stop",
		call: { name: "bash", argsRaw: JSON.stringify({ command: "sleep 99", purpose: "等待任务完成" }) },
		content: [],
		error: { code: "interrupted", name: "AbortError" },
		isError: false,
		subCalls: [],
	});
	assert.equal(stopped.state, "stopped");

	/* Invoking MbotToolCallTree passes through child slot delegation cleanly */
	let delegatedKey = "";
	toolSlot.comp({
		node: { data: { root: { callId: "c-1", name: "read_file", argsRaw: '{"path":"a.md","purpose":"读文档"}', subCalls: [] } } },
		renderSlot: (name, _owner, opts) => {
			if (name === "tool.call.toolview") delegatedKey = opts.entryKey;
			return opts.fallback;
		},
		cwd: "/home/ubuntu",
		openFile: () => {},
		inspectCall: () => {},
	});
	assert.equal(delegatedKey, "");
	console.log("ok: compact purpose-first tool-call model & slot");

	/* ── 7. Workspace tags (header slot + view model + sidebar row resolution + listSessionWorkspaces) ── */
	const wsSlot = registeredSlots.find(
		(s) => s.opts?.name === "conversation.session.header.actions" && s.opts?.id === "mbot-workspace-tag",
	);
	assert.ok(wsSlot, "expected conversation.session.header.actions id=mbot-workspace-tag registration");

	const deriveWs = plugin._deriveWorkspaceTagView;
	const resolveRow = plugin._resolveSidebarRowSessionId;
	assert.equal(typeof deriveWs, "function");
	assert.equal(typeof resolveRow, "function");

	const remoteOnline = deriveWs({ mode: "remote", login: "macbook", root: "/Users/alice", online: true });
	assert.equal(remoteOnline.kind, "remote");
	assert.equal(remoteOnline.label, "macbook");
	assert.equal(remoteOnline.offline, false);
	assert.equal(remoteOnline.title, "远程工作区：macbook:/Users/alice");

	const remoteOffline = deriveWs({ mode: "remote", login: "sii", root: "/data/sii", online: false });
	assert.equal(remoteOffline.kind, "remote");
	assert.equal(remoteOffline.label, "sii");
	assert.equal(remoteOffline.offline, true);
	assert.equal(remoteOffline.title, "远程工作区：sii:/data/sii（离线）");

	const localWs = deriveWs({ mode: "local", login: "", root: "/home/m_principal_abc", online: true });
	assert.equal(localWs.kind, "local");
	assert.equal(localWs.label, "云端");
	assert.equal(localWs.title, "云端工作区：/home/m_principal_abc");

	assert.equal(deriveWs({ mode: "none", login: "", root: "" }), null);
	assert.equal(deriveWs(null), null);

	/* React fiber lookup beats title fallback even for duplicate titles */
	const fiberRow = {
		__reactFiber$abc123: {
			memoizedProps: {},
			return: {
				memoizedProps: { node: { id: "session-mac-1" } },
			},
		},
		querySelector: () => ({ textContent: "重名会话" }),
	};
	assert.equal(resolveRow(fiberRow, new Map([["重名会话", "session-other"]])), "session-mac-1");

	/* Unique-title fallback when no React fiber exists */
	const plainRow = { querySelector: () => ({ textContent: "Reflex论文内容解析" }) };
	assert.equal(resolveRow(plainRow, new Map([["Reflex论文内容解析", "session-sii-2"]])), "session-sii-2");
	assert.equal(resolveRow(plainRow, new Map()), "");

	/* collectSessionWorkspaces reads pinned thread map, overlays cache/bindings, and isolates principals */
	const prevDshHome = process.env.DSH_HOME;
	const wsTmp = mkdtempSync(join(tmpdir(), "dsh-ws-tags-"));
	process.env.DSH_HOME = wsTmp;
	try {
		const {
			readDshPrincipalState,
			readPinnedThreadMap,
			setPinnedThread,
			writeDshPrincipalState,
		} = await import("../lib/lab/config.js");
		const { collectSessionWorkspaces } = await import("../lib/lab/workspace-fs-scripts.js");
		writeDshPrincipalState({ externalId: "dsh-u1", principalId: "p_owner_1" });
		setPinnedThread("session-r1", "t_r1", {
			ownerRef: "p_owner_1",
			isMain: true,
			lastRemoteLogin: "macbook",
			lastRemotePath: "/Users/alice",
		});
		setPinnedThread("session-l1", "t_l1", {
			ownerRef: "p_owner_1",
			lastRemoteLogin: "",
			lastRemotePath: "",
		});
		setPinnedThread("session-other-p", "t_x", {
			ownerRef: "p_owner_2",
			lastRemoteLogin: "secret-box",
			lastRemotePath: "/root",
		});
		const now = 1_700_000_000_000;
		const cache = new Map([
			["session-r1", { at: now - 1_000, value: { mode: "remote", login: "macbook", root: "/Users/alice", online: false } }],
			["session-other-p", { at: now - 1_000, value: { mode: "remote", login: "secret-box", root: "/root", online: true } }],
		]);
		const listed = collectSessionWorkspaces({
			pinned: readPinnedThreadMap(),
			activePrincipal: readDshPrincipalState()?.principalId,
			cache,
			ttlMs: 30_000,
			bindings: { "session-b1": { machine: "sii" } },
			resolveBinding: (sid) => (sid === "session-b1" ? { login: "sii", root: "/data/sii" } : null),
			nowMs: now,
		});
		assert.deepEqual(listed["session-r1"], {
			mode: "remote",
			login: "macbook",
			root: "/Users/alice",
			online: false,
			isMain: true,
			threadId: "t_r1",
		});
		assert.deepEqual(listed["session-l1"], {
			mode: "local",
			login: "",
			root: "",
			online: true,
			isMain: false,
			threadId: "t_l1",
		});
		assert.deepEqual(listed["session-b1"], {
			mode: "remote",
			login: "sii",
			root: "/data/sii",
			online: null,
			isMain: false,
			threadId: "",
		});
		assert.equal(listed["session-other-p"], undefined, "must isolate other principal sessions");
	} finally {
		if (prevDshHome === undefined) delete process.env.DSH_HOME;
		else process.env.DSH_HOME = prevDshHome;
		rmSync(wsTmp, { recursive: true, force: true });
	}
	assert.equal(wsSlot.comp({ sessionId: "" }), null);
	assert.equal(wsSlot.comp({ sessionId: "session-unmapped" }), null);

	/* Live mock-fetch integration: header tag JSX + sidebar data-mbot-ws annotation (incl. offline & legacy dedupe) */
	const makeMockRow = (sid, titleText) => {
		const attrs = new Map();
		return {
			attrs,
			__reactFiber$mock: { memoizedProps: { node: { id: sid } } },
			querySelector: (sel) => (sel === '[class*="_title"]' ? { textContent: titleText } : null),
			getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
			hasAttribute: (k) => attrs.has(k),
			setAttribute: (k, v) => attrs.set(k, String(v)),
			removeAttribute: (k) => attrs.delete(k),
		};
	};
	const rowMac = makeMockRow("session-mac", "多任务时间规划与协调");
	const rowSiiOff = makeMockRow("session-sii", "Reflex论文内容解析");
	const rowLegacy = makeMockRow("session-leg", "飞书 @macbook");
	const rowLocal = makeMockRow("session-loc", "会议开场建议");
	const livePlugin = loadClientPlugin(
		{},
		{
			rows: [rowMac, rowSiiOff, rowLegacy, rowLocal],
			fetchImpl: async (url) => {
				if (String(url).includes("/mbot-auth/session-workspaces")) {
					return {
						ok: true,
						json: async () => ({
							ok: true,
							sessions: {
								"session-mac": { mode: "remote", login: "macbook", root: "/Users/alice", online: true },
								"session-sii": { mode: "remote", login: "sii", root: "/data/sii", online: false },
								"session-leg": { mode: "remote", login: "macbook", root: "/Users/alice", online: true },
								"session-loc": { mode: "local", login: "", root: "/home/m_principal_1", online: true },
							},
						}),
					};
				}
				return { ok: false };
			},
		},
	);
	const liveSlots = [];
	const liveRoot = new Context();
	liveRoot.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			liveSlots.push({ opts, comp });
			return () => {};
		},
	});
	liveRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "session-mac", byId: {} }), subscribe: () => () => {} } });
	const liveFork = liveRoot.plugin({ name: "@lab/dsh-agent-mbot", ...livePlugin });
	await new Promise((r) => setTimeout(r, 30));

	assert.equal(rowMac.getAttribute("data-mbot-ws"), "macbook");
	assert.equal(rowMac.hasAttribute("data-mbot-ws-offline"), false);
	assert.equal(rowSiiOff.getAttribute("data-mbot-ws"), "sii");
	assert.equal(rowSiiOff.getAttribute("data-mbot-ws-offline"), "true");
	assert.equal(rowLegacy.hasAttribute("data-mbot-ws"), false, "must not duplicate tag when title still has legacy @login");
	assert.equal(rowLocal.hasAttribute("data-mbot-ws"), false, "local sessions stay unadorned in sidebar");

	const liveHeaderSlot = liveSlots.find((s) => s.opts?.id === "mbot-workspace-tag");
	const macTag = liveHeaderSlot.comp({ sessionId: "session-mac" });
	assert.equal(macTag.props.className, "mbot-ws-header-tag");
	assert.equal(macTag.props["data-kind"], "remote");
	assert.equal(macTag.props["data-offline"], undefined);
	assert.equal(macTag.props.title, "远程工作区：macbook:/Users/alice");
	assert.equal(macTag.props.children[1].props.children, "macbook");

	const siiTag = liveHeaderSlot.comp({ sessionId: "session-sii" });
	assert.equal(siiTag.props["data-offline"], "true");
	assert.equal(siiTag.props.children[2].props.children, "离线");

	const locTag = liveHeaderSlot.comp({ sessionId: "session-loc" });
	assert.equal(locTag.props["data-kind"], "local");
	assert.equal(locTag.props.children[1].props.children, "云端");
	assert.equal(locTag.props.title, "云端工作区：/home/m_principal_1");

	liveFork.dispose();
	console.log("ok: workspace tag slot, view model, row resolution, and principal isolation");
}

/* ── 8. ReactLoopAgent idle direct wakeup (no transient QueueDock flash; running queue intact) ── */
{
	const loopSrc = readFileSync(join(ROOT, "lib/index.js"), "utf8");
	const start = loopSrc.indexOf("var ReactLoopAgent = class {");
	const end = loopSrc.indexOf("\n//#endregion", start);
	assert.ok(start >= 0 && end > start, "expected ReactLoopAgent class in lib/index.js");
	const classSrc = loopSrc.slice(start, end);

	const makeAgent = (stepImpl, { onStatus, stateOf } = {}) => {
		const emitted = [];
		const nextTurn = [];
		const nextStep = [];
		const spliceCalls = [];
		const sandbox = {
			Promise, WeakSet, AbortController, Error, Set, Map, console,
			LlmError: class LlmError extends Error {},
			errorChain: (e) => String(e?.message || e),
			createScope: (loopCtx) => ({ ctx: { sessionProjections: loopCtx.sessionProjections } }),
			agentEvents: (_ctx, agent) => ({
				emit(name, payload) {
					emitted.push({ name, payload });
					if (name === "agent/status") onStatus?.(payload.status, agent);
				},
				waterfall: async (_name, _input, fallback) => fallback(),
				serial: async () => {},
			}),
			ReactLoopInbox: class {
				get nextTurn() { return nextTurn; }
				get nextStep() { return nextStep; }
				get hasPending() { return nextTurn.length > 0 || nextStep.length > 0; }
				clear() { nextStep.length = 0; nextTurn.length = 0; }
				splice(target, pos, del, ins) {
					spliceCalls.push({ target, pos, del, ins: Array.from(ins, (m) => m.id) });
					const arr = target === "next-turn" ? nextTurn : nextStep;
					const idx = pos === Infinity ? arr.length : pos;
					return arr.splice(idx, del, ...ins);
				}
				claim(target, turn) {
					const out = nextStep.splice(0, nextStep.length);
					if (target === "next-turn" && nextTurn.length > 0) out.push(...nextTurn.splice(0, 1));
					for (const message of out) emitted.push({ name: "agent/inbox/claimed", payload: { message, turn } });
					return out;
				}
			},
			RuntimeContextProjection: class { project() { return undefined; } },
			SystemPromptProjection: class {},
			assembleContextFor: () => ({}),
			renderContextSections: () => [],
			joinContextSections: () => "",
			AssistantStreamAttempt: class {},
			labStep: (agent, decision) => stepImpl(agent, decision),
		};
		vm.runInNewContext(`${classSrc}\nthis.ReactLoopAgent = ReactLoopAgent;`, sandbox, { filename: "lib/index.js" });
		const loopCtx = {
			sessionProjections: { stateOf: stateOf || (() => ({ lastTurn: 0 })) },
			agents: { withInitiator: (_a, fn) => fn() },
			systemPrompt: { assemble: async () => ({}) },
		};
		const session = {
			id: "session-test",
			surface: { replaceGeneration: 0 },
			append: (type, data) => ({ type, data }),
		};
		const agent = new sandbox.ReactLoopAgent(loopCtx, "session-test", {}, session);
		return { agent, emitted, spliceCalls, nextTurn, nextStep };
	};

	/* 8a. Idle wakeup skips inbox.splice; mid-turn followup keeps inbox.splice ("next-turn") */
	const seen1 = [];
	let releaseFirst;
	const firstGate = new Promise((r) => { releaseFirst = r; });
	const c1 = makeAgent(async (_agent, decision) => {
		const ids = Array.from(decision.messages, (m) => m.id);
		seen1.push(ids);
		if (ids[0] === "m1") await firstGate;
		return { kind: "completed" };
	});
	c1.agent.followup({ id: "m1", content: [{ type: "text", text: "hi" }], source: { kind: "user", rpcId: "r1" } });
	await new Promise((r) => setTimeout(r, 15));
	assert.deepEqual(c1.spliceCalls, [], "idle wakeup must not emit transient inbox splice");
	assert.deepEqual(seen1, [["m1"]]);
	assert.equal(c1.emitted.filter((e) => e.name === "agent/inbox/claimed").length, 1);

	c1.agent.followup({ id: "m2", content: [{ type: "text", text: "later" }], source: { kind: "user", rpcId: "r2" } });
	assert.equal(c1.spliceCalls.length, 1);
	assert.equal(c1.spliceCalls[0].target, "next-turn");
	assert.deepEqual(c1.spliceCalls[0].ins, ["m2"]);
	releaseFirst();
	await c1.agent.whenIdle();
	assert.deepEqual(seen1, [["m1"], ["m2"]]);
	assert.equal(c1.nextTurn.length, 0);
	assert.equal(c1.agent.directIdleMessages, undefined);

	/* 8b. Idle inject (wakeup=false) buffers without waking; subsequent followup preserves FIFO */
	const seen2 = [];
	const c2 = makeAgent(async (_agent, decision) => {
		seen2.push(Array.from(decision.messages, (m) => m.id));
		return { kind: "completed" };
	});
	c2.agent.inject({ id: "m3", content: [], source: { kind: "system" } });
	assert.equal(c2.agent.status, "idle");
	c2.agent.followup({ id: "m4", content: [], source: { kind: "user" } });
	await c2.agent.whenIdle();
	assert.deepEqual(seen2, [["m3", "m4"]]);
	assert.equal(c2.spliceCalls.length, 2);

	/* 8c. Reentrant cancel(keepInbox:false) inside agent/status discards directIdleMessages */
	let steps3 = 0;
	const c3 = makeAgent(
		async () => { steps3 += 1; return { kind: "completed" }; },
		{ onStatus: (st, a) => { if (st === "running") a.cancel({ kind: "user" }, { keepInbox: false }); } },
	);
	c3.agent.followup({ id: "m5", content: [], source: { kind: "user" } });
	await c3.agent.whenIdle();
	assert.equal(steps3, 0);
	assert.equal(c3.nextTurn.length, 0);
	assert.deepEqual(c3.emitted.filter((e) => e.name === "agent/inbox/discarded").map((e) => e.payload.message.id), ["m5"]);

	/* 8d. Reentrant cancel(keepInbox:true) inside agent/status preserves directIdleMessages in next-turn */
	let steps4 = 0;
	const c4 = makeAgent(
		async () => { steps4 += 1; return { kind: "completed" }; },
		{ onStatus: (st, a) => { if (st === "running") a.cancel({ kind: "user" }, { keepInbox: true }); } },
	);
	c4.agent.followup({ id: "m6", content: [], source: { kind: "user" } });
	await c4.agent.whenIdle();
	assert.equal(steps4, 0);
	assert.deepEqual(Array.from(c4.nextTurn, (m) => m.id), ["m6"]);

	/* 8e. External mirror appended turns while idle: next native turn continues after session lastTurn (no regression) */
	let sessionLastTurn = 45;
	const seenTurns = [];
	const c5 = makeAgent(
		async (agent) => {
			seenTurns.push(agent.phase.turn);
			return { kind: "completed" };
		},
		{ stateOf: () => ({ lastTurn: sessionLastTurn }) },
	);
	sessionLastTurn = 48;
	c5.agent.followup({ id: "m7", content: [], source: { kind: "user" } });
	await c5.agent.whenIdle();
	assert.deepEqual(seenTurns, [49]);
	assert.equal(c5.agent.phase.lastTurn, 49);

	/* 8f. steer() while running triggers abort-and-wake: keeps queued followup, keeps rapid double-steer FIFO */
	const seenSteer = [];
	const abortedIds = [];
	let releaseT1;
	const t1Gate = new Promise((r) => { releaseT1 = r; });
	const c6 = makeAgent(async (agent, decision) => {
		const ids = Array.from(decision.messages, (m) => m.id);
		seenSteer.push(ids);
		if (ids[0] === "run-1") {
			agent.phase.abort.signal.addEventListener("abort", () => {
				abortedIds.push("run-1");
				releaseT1();
			});
			await t1Gate;
			agent.phase.abort.signal.throwIfAborted();
		}
		return { kind: "completed" };
	});
	c6.agent.followup({ id: "run-1", content: [], source: { kind: "user" } });
	await new Promise((r) => setTimeout(r, 15));
	c6.agent.followup({ id: "queued-1", content: [], source: { kind: "user" } });
	c6.agent.steer({ id: "steer-1", content: [], source: { kind: "user" } });
	c6.agent.steer({ id: "steer-2", content: [], source: { kind: "user" } });
	await c6.agent.whenIdle();
	assert.deepEqual(abortedIds, ["run-1"]);
	assert.deepEqual(seenSteer, [["run-1"], ["steer-1"], ["steer-2"], ["queued-1"]]);
	assert.equal(c6.agent.steeredCount, 0);

	/* 8g. steer() while idle takes directIdleMessages fast path (zero transient inbox splice) */
	const seenIdleSteer = [];
	const c7 = makeAgent(async (_agent, decision) => {
		seenIdleSteer.push(Array.from(decision.messages, (m) => m.id));
		return { kind: "completed" };
	});
	c7.agent.steer({ id: "idle-s1", content: [], source: { kind: "user" } });
	await c7.agent.whenIdle();
	assert.deepEqual(c7.spliceCalls, []);
	assert.deepEqual(seenIdleSteer, [["idle-s1"]]);

	/* 8h. Explicit stop (keepInbox:false) after steer discards steered messages and resets steeredCount */
	let releaseT8;
	const t8Gate = new Promise((r) => { releaseT8 = r; });
	const seen8 = [];
	const c8 = makeAgent(async (agent, decision) => {
		const ids = Array.from(decision.messages, (m) => m.id);
		seen8.push(ids);
		if (ids[0] === "run-8") {
			await t8Gate;
			agent.phase.abort.signal.throwIfAborted();
		}
		return { kind: "completed" };
	});
	c8.agent.followup({ id: "run-8", content: [], source: { kind: "user" } });
	await new Promise((r) => setTimeout(r, 15));
	c8.agent.steer({ id: "steer-drop", content: [], source: { kind: "user" } });
	c8.agent.cancel({ kind: "user" }, { keepInbox: false });
	releaseT8();
	await c8.agent.whenIdle();
	assert.deepEqual(seen8, [["run-8"]]);
	assert.equal(c8.nextTurn.length, 0);
	assert.equal(c8.agent.steeredCount, 0);

	console.log("ok: ReactLoopAgent direct idle wakeup, turn resync, and abort-and-wake steer");
}

/* ── 9. Personal-bot main thread default nav, digest card view, source badges & trajectory toggle ── */
{
	/* 9a. Real @deepseek-ai/dsh-session schema check for command/run + command/done (`mbot-digest`) */
	const { SessionStore, adoptSessionEvent } = await import(`${DSH_MODULES}/dsh-session/lib/index.js`);
	const { buildMirrorTurnEvents } = await import("../lib/lab/title-format.js");
	const mirrored = buildMirrorTurnEvents(
		[
			{
				seq: 10,
				role: "assistant",
				kind: "digest_card",
				category: "topic",
				title: "接口鉴权方案",
				summary: "改用 short-lived token + cookie",
				bullets: ["过期时间 15 分钟", "refresh 走 HttpOnly"],
				source_thread_id: "t_auth_topic",
				status: "finished",
				content: "改用 short-lived token + cookie",
				timestamp: "2026-12-06T10:00:00+00:00",
			},
		],
		{ startSeq: 0, startTurn: 1 },
	);
	assert.equal(mirrored.length, 2);
	const digCtx = new Context();
	const digStore = new SessionStore(digCtx);
	const digSession = digStore.create("session-digest-test", { meta: { cwd: "/home/ubuntu" } });
	const appendedRun = digSession.append(mirrored[0].type, mirrored[0].data);
	const appendedDone = digSession.append(mirrored[1].type, mirrored[1].data);
	assert.equal(appendedRun.type, "command/run");
	assert.equal(appendedDone.type, "command/done");
	if (typeof adoptSessionEvent === "function") {
		assert.equal(adoptSessionEvent(JSON.parse(JSON.stringify(appendedRun))).data.name, "mbot-digest");
		assert.equal(adoptSessionEvent(JSON.parse(JSON.stringify(appendedDone))).data.kind, "success");
	}

	/* 9b. Pure client helpers + slot rendering (collapsed & expanded with 打开原话题) + source micro-badges */
	let forceDigestOpen = false;
	let stateCallIdx = 0;
	const makeMockUserFlow = (msgId) => {
		const attrs = new Map();
		const timeEl = {
			attrs,
			getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
			hasAttribute: (k) => attrs.has(k),
			setAttribute: (k, v) => attrs.set(k, String(v)),
			removeAttribute: (k) => attrs.delete(k),
		};
		return {
			timeEl,
			__reactFiber$u: { memoizedProps: { node: { data: { id: msgId } } } },
			querySelector: (sel) => (sel === '[class*="_timeStart"]' ? timeEl : null),
		};
	};
	const flowFeishu = makeMockUserFlow("mbot-src-feishu-abc");
	const flowCli = makeMockUserFlow("mbot-src-cli-def");
	const flowWeb = makeMockUserFlow("plain-web-uuid-123");
	const p = loadClientPlugin(
		{},
		{
			userFlows: [flowFeishu, flowCli, flowWeb],
			useStateImpl: (init) => {
				const idx = stateCallIdx++;
				if (idx === 0 && typeof init === "boolean") return [forceDigestOpen, () => {}];
				return [typeof init === "function" ? init() : init, () => {}];
			},
			fetchImpl: async (url) => {
				if (String(url).includes("/mbot-auth/session-workspaces")) {
					return {
						ok: true,
						json: async () => ({
							ok: true,
							sessions: {
								"session-main": { mode: "remote", login: "macbook", root: "/Users/alice", online: true, isMain: true, threadId: "t_main" },
								"session-topic-1": { mode: "local", login: "", root: "/home/u", online: true, isMain: false, threadId: "t_auth_topic" },
							},
						}),
					};
				}
				return { ok: false };
			},
		},
	);

	/* Channel badges */
	assert.equal(p._extractChannelBadgeFromId("mbot-src-feishu-111"), "飞书");
	assert.equal(p._extractChannelBadgeFromId("mbot-src-cli-222"), "CLI");
	assert.equal(p._extractChannelBadgeFromId("mbot-src-shuiyuan-333"), "水源");
	assert.equal(p._extractChannelBadgeFromId("mbot-src-mcp-444"), "MCP");
	assert.equal(p._extractChannelBadgeFromId("mbot-src-dsh-555"), "");
	assert.equal(p._extractChannelBadgeFromId("mbot-src-web-666"), "");
	assert.equal(p._extractChannelBadgeFromId("550e8400-e29b-41d4-a716-446655440000"), "");

	/* Default session picker always prefers mainSessionId over newer topic; falls back to 主对话 title */
	const snap = {
		ids: ["session-main", "session-topic-1"],
		byId: {
			"session-main": { id: "session-main", blank: false, title: "主对话", updatedAt: 1000 },
			"session-topic-1": { id: "session-topic-1", blank: false, title: "新话题", updatedAt: 9000 },
		},
	};
	assert.equal(p._pickDefaultSessionId(snap, { archivedSessionIds: [] }, "session-main"), "session-main");
	assert.equal(p._pickDefaultSessionId(snap, { archivedSessionIds: [] }, ""), "session-main");
	snap.byId["session-main"].title = "日常";
	assert.equal(p._pickDefaultSessionId(snap, { archivedSessionIds: [] }, "session-main"), "session-main");
	assert.equal(p._pickDefaultSessionId(snap, { archivedSessionIds: [] }, ""), "session-topic-1");

	/* parseDigestCommandNode covers topic/archived/cron/failed */
	const parsedTopic = p._parseDigestCommandNode({
		args: mirrored[0].data.args,
		outcome: { kind: "success", text: mirrored[1].data.text },
	});
	assert.equal(parsedTopic.category, "topic");
	assert.equal(parsedTopic.badge, "话题结论");
	assert.equal(parsedTopic.title, "接口鉴权方案");
	assert.deepEqual(Array.from(parsedTopic.bullets), ["过期时间 15 分钟", "refresh 走 HttpOnly"]);
	assert.equal(parsedTopic.sourceThreadId, "t_auth_topic");
	assert.equal(parsedTopic.isError, false);

	const parsedArchived = p._parseDigestCommandNode({
		args: JSON.stringify({ category: "topic", title: "旧话题", summary: "已收尾", status: "archived" }),
		outcome: { kind: "success", text: "已收尾" },
	});
	assert.equal(parsedArchived.statusLabel, "已归档");
	const parsedCronErr = p._parseDigestCommandNode({
		args: JSON.stringify({ category: "cron", title: "backup", status: "failed" }),
		outcome: { kind: "error", text: "磁盘空间不足" },
	});
	assert.equal(parsedCronErr.badge, "定时任务");
	assert.equal(parsedCronErr.isError, true);
	assert.equal(parsedCronErr.statusLabel, "失败");

	/* Slots + source badges inside Cordis runtime */
	const slots = [];
	const openedSessions = [];
	const root = new Context();
	root.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			slots.push({ opts, comp });
			return () => {};
		},
	});
	root.provide("sessions", {
		list: { getSnapshot: () => ({ current: "session-main", byId: snap.byId }), subscribe: () => () => {} },
		open: (sid) => openedSessions.push(sid),
	});
	const fork = root.plugin({ name: "@lab/dsh-agent-mbot", ...p });
	await new Promise((r) => setTimeout(r, 30));

	/* Source badges set in 主对话 only for non-web channels */
	assert.equal(flowFeishu.timeEl.getAttribute("data-mbot-src"), "飞书");
	assert.equal(flowCli.timeEl.getAttribute("data-mbot-src"), "CLI");
	assert.equal(flowWeb.timeEl.hasAttribute("data-mbot-src"), false);

	/* Trajectory toggle registered in header utilities */
	const trajSlot = slots.find(
		(s) => s.opts?.name === "conversation.session.header.utilities" && s.opts?.id === "mbot-trajectory-toggle",
	);
	assert.ok(trajSlot, "expected mbot-trajectory-toggle slot");

	/* Digest commandview renders collapsed by default, then expanded with 打开原话题 CTA */
	const digestSlot = slots.find(
		(s) => s.opts?.name === "conversation.chat.commandview" && s.opts?.key === "mbot-digest",
	);
	assert.ok(digestSlot, "expected mbot-digest commandview slot");
	const sampleNode = { args: mirrored[0].data.args, outcome: { kind: "success", text: mirrored[1].data.text }, time: Date.now() };
	forceDigestOpen = false;
	stateCallIdx = 0;
	const collapsedEl = digestSlot.comp({ node: sampleNode });
	assert.equal(collapsedEl.props.className, "mbot-digest");
	assert.equal(collapsedEl.props["data-open"], undefined);
	assert.equal(collapsedEl.props.children[1], false);

	forceDigestOpen = true;
	stateCallIdx = 0;
	const expandedEl = digestSlot.comp({ node: sampleNode });
	assert.equal(expandedEl.props["data-open"], "true");
	const bodyEl = expandedEl.props.children[1];
	const footEl = bodyEl.props.children[1];
	const openTopicBtn = footEl.props.children.find((c) => c && c.props?.children === "打开原话题");
	assert.ok(openTopicBtn, "expected 打开原话题 button when sourceThreadId maps to a session");
	openTopicBtn.props.onClick();
	assert.deepEqual(openedSessions, ["session-topic-1"]);

	/* Cron digest card: strips markdown in preview, defaults to open, renders full 8k text via native React.memo MarkdownText */
	function FakeMarkdownText(props) {
		return { type: "md", props };
	}
	const MemoMarkdownText = {
		$$typeof: Symbol.for("react.memo"),
		type: FakeMarkdownText,
		compare: null,
	};
	const cronSlots = [];
	const cronRoot = new Context();
	cronRoot.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			cronSlots.push({ opts, comp });
			return () => {};
		},
	});
	cronRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "session-main", byId: {} }), subscribe: () => () => {} } });
	const cronPlugin = loadClientPlugin({}, { markdownText: MemoMarkdownText });
	const cronFork = cronRoot.plugin({ name: "@lab/dsh-agent-mbot", ...cronPlugin });
	await new Promise((r) => setTimeout(r, 20));
	const cronDigestSlot = cronSlots.find(
		(s) => s.opts?.name === "conversation.chat.commandview" && s.opts?.key === "mbot-digest",
	);
	const longCronMd = "**paper-radar | 2026-12-07**\n\n## 今日主推\n\n" + "[Being Before Seeing](https://arxiv.org/abs/2612.07009) ".repeat(140);
	assert.ok(longCronMd.length > 7500);
	const cronMirrored = buildMirrorTurnEvents(
		[{ seq: 11, role: "assistant", kind: "cron_result", job_name: "hf_daily_papers_push", status: "finished", content: longCronMd, timestamp: "2026-12-07T10:12:31+00:00" }],
		{ startSeq: 0, startTurn: 1 },
	);
	const parsedCronMd = cronPlugin._parseDigestCommandNode({
		args: cronMirrored[0].data.args,
		outcome: { kind: "success", text: cronMirrored[1].data.text },
	});
	assert.equal(parsedCronMd.summary, "paper-radar | 2026-12-07");
	assert.ok(!parsedCronMd.summary.includes("**"));
	const cronRendered = cronDigestSlot.comp({
		node: { args: cronMirrored[0].data.args, outcome: { kind: "success", text: cronMirrored[1].data.text }, time: Date.now() },
	});
	assert.equal(cronRendered.props["data-open"], "true", "cron digest card should default to expanded");
	const cronBody = cronRendered.props.children[1];
	const mdWrap = cronBody.props.children[0];
	assert.equal(mdWrap.props.className, "mbot-digest-md");
	assert.equal(mdWrap.props.children.type, MemoMarkdownText);
	assert.equal(mdWrap.props.children.props.text, longCronMd.trim());
	assert.equal(mdWrap.props.children.props.labels.code.copyLabel, "复制");
	/* Fallback to <pre className="mbot-digest-raw"> when ui-primitives is unavailable or not a React component */
	for (const badMd of [null, { $$typeof: Symbol.for("react.element") }, {}]) {
		const fbSlots = [];
		const fbRoot = new Context();
		fbRoot.provide("slots", {
			inject: (_n, fn) => fn(),
			register: (opts, comp) => {
				fbSlots.push({ opts, comp });
				return () => {};
			},
		});
		fbRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "session-main", byId: {} }), subscribe: () => () => {} } });
		const fbFork = fbRoot.plugin({ name: "@lab/dsh-agent-mbot", ...loadClientPlugin({}, { markdownText: badMd }) });
		await new Promise((r) => setTimeout(r, 10));
		const fbSlot = fbSlots.find(
			(s) => s.opts?.name === "conversation.chat.commandview" && s.opts?.key === "mbot-digest",
		);
		const fbEl = fbSlot.comp({
			node: { args: cronMirrored[0].data.args, outcome: { kind: "success", text: cronMirrored[1].data.text }, time: Date.now() },
		});
		const fbPre = fbEl.props.children[1].props.children[0];
		assert.equal(fbPre.type, "pre");
		assert.equal(fbPre.props.className, "mbot-digest-raw");
		await fbFork.dispose();
	}
	/* Error boundary catches MarkdownText render crash, falls back to <pre>, and resets when text changes */
	class FakeComponent {
		constructor(props) {
			this.props = props;
		}
		setState(u) {
			this.state = { ...this.state, ...(typeof u === "function" ? u(this.state) : u) };
		}
	}
	const ebSlots = [];
	const ebRoot = new Context();
	ebRoot.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			ebSlots.push({ opts, comp });
			return () => {};
		},
	});
	ebRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "session-main", byId: {} }), subscribe: () => () => {} } });
	const ebFork = ebRoot.plugin({
		name: "@lab/dsh-agent-mbot",
		...loadClientPlugin({}, { markdownText: MemoMarkdownText, componentClass: FakeComponent }),
	});
	await new Promise((r) => setTimeout(r, 10));
	const ebSlot = ebSlots.find(
		(s) => s.opts?.name === "conversation.chat.commandview" && s.opts?.key === "mbot-digest",
	);
	const ebEl = ebSlot.comp({
		node: { args: cronMirrored[0].data.args, outcome: { kind: "success", text: cronMirrored[1].data.text }, time: Date.now() },
	});
	const boundaryEl = ebEl.props.children[1].props.children[0].props.children;
	assert.equal(boundaryEl.type.name, "DigestMarkdownBoundary");
	assert.equal(boundaryEl.props.children.type, MemoMarkdownText);
	const ebInst = new boundaryEl.type(boundaryEl.props);
	assert.equal(ebInst.render().type, MemoMarkdownText);
	ebInst.setState(boundaryEl.type.getDerivedStateFromError(new Error("boom")));
	const ebFb = ebInst.render();
	assert.equal(ebFb.type, "pre");
	assert.equal(ebFb.props.className, "mbot-digest-raw");
	assert.equal(ebFb.props.children, longCronMd.trim());
	ebInst.props = { ...boundaryEl.props, text: "## refreshed" };
	ebInst.componentDidUpdate({ text: longCronMd.trim() });
	assert.equal(ebInst.state.hasError, false);
	await ebFork.dispose();
	/* Topic card still defaults to collapsed when using default useState */
	const topicDefaultEl = cronDigestSlot.comp({ node: sampleNode });
	assert.equal(topicDefaultEl.props["data-open"], undefined, "topic digest card should stay default-collapsed");
	await cronFork.dispose();

	/* Locale overrides rename section header to 话题 and new session to 新话题 */
	const wsZh = { "section.sessions": "会话" };
	const sbZh = { "session.new": "新会话" };
	const locRoot = new Context();
	const locDicts = new Map([
		["workspace", new Map([["zh", wsZh]])],
		["sidebar", new Map([["zh", sbZh]])],
	]);
	locRoot.provide("slots", { inject: (_n, fn) => fn(), register: () => () => {} });
	locRoot.provide("sessions", { list: { getSnapshot: () => ({ current: "" }), subscribe: () => () => {} } });
	locRoot.provide("locale", { dicts: locDicts, snapshot: { active: "zh" }, publish() {}, register: () => () => {} });
	const locFork = locRoot.plugin({ name: "@lab/dsh-agent-mbot", ...loadClientPlugin() });
	await new Promise((r) => setTimeout(r, 20));
	assert.equal(wsZh["section.sessions"], "话题");
	assert.equal(sbZh["session.new"], "新话题");
	await locFork.dispose();
	await fork.dispose();
	console.log("ok: main thread default nav, digest commandview, source badges, trajectory toggle & locale");
}

/* ── 10. lab events: failed tool message precedence, llm_retry trace, and readable final errors ── */
{
	const { toLabEvents } = await import("../lib/lab/events.js");
	const { LabTurn } = await import("../lib/lab/turn.js");

	async function* fakeFrames() {
		yield {
			stream: true,
			event: "trace",
			data: {
				type: "tool_result",
				tool_call_id: "c-deny",
				name: "bash",
				success: false,
				message: "审查拒绝：sudo 提权读取当前身份无权限的文件",
				data_preview: '{"command":"sudo -n cp a b","permission_id":"review-1234567890ab","user_instruction":""}',
			},
		};
		yield {
			stream: true,
			event: "trace",
			data: {
				type: "tool_result",
				tool_call_id: "c-shell",
				name: "bash",
				success: false,
				message: "命令执行结束，返回码为 1",
				data_preview: "--- stderr ---\ncp: Permission denied",
			},
		};
		yield {
			stream: true,
			event: "trace",
			data: {
				type: "llm_retry",
				retry_id: "retry-abc123",
				retry: 1,
				max_retries: 5,
				delay_ms: 2000,
				provider: "opencode",
				code: "RATE_LIMIT",
				message: "上游限流 (429)：The inference service is overloaded.",
			},
		};
		yield {
			stream: true,
			event: "trace",
			data: {
				type: "llm_retry_started",
				retry_id: "retry-abc123",
				retry: 1,
			},
		};
		yield {
			stream: true,
			event: "final",
			ok: false,
			error: "Error code: 429 - overloaded",
			error_info: {
				kind: "rate_limit",
				label: "上游限流",
				http_status: 429,
				message: "The inference service is overloaded.",
				hint: "短时并发/限流，通常几十秒到几分钟恢复",
			},
		};
	}

	const collected = [];
	for await (const ev of toLabEvents(fakeFrames())) collected.push(ev);
	assert.equal(collected[0].type, "tool-result");
	assert.equal(collected[0].text, "审查拒绝：sudo 提权读取当前身份无权限的文件");
	assert.equal(collected[1].type, "tool-result");
	assert.ok(collected[1].text.includes("cp: Permission denied"));
	assert.ok(collected[1].text.includes("返回码为 1"));
	assert.equal(collected[2].type, "llm-retry");
	assert.equal(collected[2].retryId, "retry-abc123");
	assert.equal(collected[2].code, "RATE_LIMIT");
	assert.equal(collected[3].type, "llm-retry-started");
	assert.equal(collected[3].retry, 1);
	assert.equal(collected[4].type, "final");
	assert.equal(collected[4].ok, false);

	/* Verify LabTurn surfaces structured error_info + string error cleanly instead of generic "mbot 回合失败" */
	const dummyTurn = new LabTurn({ session: { id: "s1" } }, 1, new AbortController().signal, null);
	dummyTurn.iterator = (async function* () {
		yield collected[4];
	})();
	await assert.rejects(
		() => dummyTurn.next(),
		(err) => {
			assert.equal(err.code, "RATE_LIMIT");
			assert.ok(err.message.includes("上游限流 (429)"));
			assert.ok(err.message.includes("overloaded"));
			return true;
		},
	);
	console.log("ok: failed tool error precedence, llm_retry trace & final error formatting");
}

/* ── 11. workspace_path preference, binary preview plugin registration, download URL & wake/job digest categories ── */
{
	/* partitionReplyAttachments prefers explicit workspace_path over remote cloud cache path */
	const res = partitionReplyAttachments([
		{
			type: "file",
			path: "/tmp/macchiato_remote_media_0/slides-0123456789.pptx",
			workspace_path: "/Users/alice/Desktop/quarterly-report.pptx",
			file_name: "quarterly-report.pptx",
		},
	]);
	assert.deepEqual(res.presented, [{ path: "/Users/alice/Desktop/quarterly-report.pptx" }]);
	assert.deepEqual(res.fallbackLines, []);

	/* Client plugin registers binary document previewer (PPTX/DOCX/ZIP) and parses wake/job digest categories */
	const previewDefs = [];
	const docSlots = [];
	const root = new Context();
	root.provide("slots", {
		inject: (_n, fn) => fn(),
		register: (opts, comp) => {
			docSlots.push({ opts, comp });
			return () => {};
		},
	});
	root.provide("sessions", { list: { getSnapshot: () => ({ current: "session-1", byId: {} }), subscribe: () => () => {} } });
	root.provide("documentPreviews", {
		register: (def) => {
			previewDefs.push(def);
			return () => {};
		},
	});
	const plugin = loadClientPlugin();
	const fork = root.plugin({ name: "@lab/dsh-agent-mbot", ...plugin });
	await new Promise((r) => setTimeout(r, 20));

	assert.ok(plugin._OFFICE_PREVIEW_EXTENSIONS.includes("pptx"));
	assert.ok(plugin._OFFICE_PREVIEW_EXTENSIONS.includes("docx"));
	assert.ok(plugin._OFFICE_PREVIEW_EXTENSIONS.includes("xlsx"));
	assert.ok(plugin._BINARY_PREVIEW_EXTENSIONS.includes("zip"));
	assert.ok(plugin._BINARY_PREVIEW_EXTENSIONS.includes("ppt"));
	assert.ok(!plugin._BINARY_PREVIEW_EXTENSIONS.includes("pptx"));
	assert.equal(previewDefs.length, 2);
	const officeDef = previewDefs.find((d) => d.id === "@lab/dsh-agent-mbot/office");
	const binaryDef = previewDefs.find((d) => d.id === "@lab/dsh-agent-mbot/binary");
	assert.ok(officeDef);
	assert.ok(binaryDef);
	assert.equal(officeDef.priority, "external");
	assert.equal(officeDef.loading, "bytes-complete");
	assert.equal(binaryDef.priority, "external");
	assert.equal(binaryDef.loading, "bytes-complete");

	const officeSlot = docSlots.find(
		(s) => s.opts?.name === "sidebar.right.tab.document" && s.opts?.key === "@lab/dsh-agent-mbot/office",
	);
	assert.ok(officeSlot);
	const renderedPptx = officeSlot.comp({
		resourceAddress: "dsh-resource://file/session/session-1/Users/alice/Desktop/quarterly-report.pptx",
		content: { kind: "bytes", data: new Uint8Array(2048) },
	});
	assert.equal(renderedPptx.props["data-mbot-office-preview"], "pptx");
	const renderedDocx = officeSlot.comp({
		resourceAddress: "dsh-resource://file/session/session-1/docs/report.docx",
		content: { kind: "bytes", data: new Uint8Array(1024) },
	});
	assert.equal(renderedDocx.props["data-mbot-office-preview"], "docx");
	const renderedXlsx = officeSlot.comp({
		resourceAddress: "dsh-resource://file/session/session-1/data/metrics.xlsx",
		content: { kind: "bytes", data: new Uint8Array(512) },
	});
	assert.equal(renderedXlsx.props["data-mbot-office-preview"], "xlsx");

	const binSlot = docSlots.find(
		(s) => s.opts?.name === "sidebar.right.tab.document" && s.opts?.key === "@lab/dsh-agent-mbot/binary",
	);
	assert.ok(binSlot);
	const renderedBin = binSlot.comp({
		resourceAddress: "dsh-resource://file/session/session-1/Users/alice/Desktop/archive.zip",
		content: { kind: "bytes", data: new Uint8Array(2048) },
	});
	assert.equal(renderedBin.props["data-mbot-binary-preview"], true);

	assert.equal(plugin._classifyOfficeExtension("slides.PPTX"), "pptx");
	assert.equal(plugin._classifyOfficeExtension("report.docx"), "docx");
	assert.equal(plugin._classifyOfficeExtension("sheet.xls"), "xlsx");
	assert.equal(plugin._classifyOfficeExtension("old.ppt"), "");

	const emptyGrid = plugin._buildXlsxSheetGrid({});
	assert.equal(emptyGrid.rows.length, 0);
	assert.equal(emptyGrid.totalRows, 0);

	const grid = plugin._buildXlsxSheetGrid(
		{
			"!ref": "A1:C3",
			"!merges": [{ s: { r: 0, c: 0 }, e: { r: 0, c: 1 } }],
			A1: { v: "标题", w: "标题" },
			C1: { v: new Date(2026, 11, 8, 0, 0, 0) },
			A2: { v: 42, w: "42" },
			B2: { v: "<script>alert(1)</script>" },
			C3: { v: "尾行" },
		},
		{ maxRows: 2, maxCols: 3 },
	);
	assert.equal(grid.totalRows, 3);
	assert.equal(grid.renderedRows, 2);
	assert.equal(grid.truncatedRows, true);
	assert.equal(grid.truncatedCols, false);
	assert.equal(
		grid.columns.map((c) => c.label).join(","),
		"A,B,C",
	);
	assert.equal(grid.rows[0].cells.length, 2);
	assert.equal(grid.rows[0].cells[0].colSpan, 2);
	assert.equal(grid.rows[0].cells[0].text, "标题");
	assert.equal(grid.rows[0].cells[1].text, "2026-12-08");
	assert.equal(grid.rows[1].cells[1].text, "<script>alert(1)</script>");

	const parsedAddr = plugin._parseSessionFileAddress("dsh-resource://file/session/session-1/Users/alice/Desktop/demo.pptx");
	assert.equal(parsedAddr.sessionId, "session-1");
	assert.equal(parsedAddr.path, "Users/alice/Desktop/demo.pptx");
	assert.equal(plugin._formatByteSize(512), "512 B");
	assert.equal(plugin._formatByteSize(2048), "2.0 KB");
	assert.equal(plugin._formatByteSize(2 * 1024 * 1024), "2.00 MB");
	assert.equal(
		plugin._buildFileDownloadUrl("session-1", "/Users/alice/Desktop/slides.pptx"),
		"/mbot-auth/file-download?sessionId=session-1&path=%2FUsers%2Falice%2FDesktop%2Fslides.pptx",
	);

	const wakeDigest = plugin._parseDigestCommandNode({
		args: JSON.stringify({ category: "wake", title: "autocanvas-下课查签", summary: "检查状态", status: "finished" }),
		outcome: { kind: "success", text: "检查状态" },
	});
	assert.equal(wakeDigest.badge, "定时唤醒");
	assert.equal(wakeDigest.statusLabel, "");

	const timedOutJob = plugin._parseDigestCommandNode({
		args: JSON.stringify({ category: "job", title: "pytest", summary: "已超时", status: "timed_out" }),
		outcome: { kind: "error", text: "timed out" },
	});
	assert.equal(timedOutJob.badge, "后台任务");
	assert.equal(timedOutJob.statusLabel, "超时");
	assert.equal(timedOutJob.isError, true);

	await fork.dispose();
	console.log("ok: binary previewer, download URLs, workspace_path & wake/job digest categories");
}

process.exit(0);
