#!/usr/bin/env node
/**
 * 离线验证跨平台 `workspace-fs-scripts.js`（路径前缀映射、防越界、macOS/Linux 通用 python3 脚本）。
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
	buildFindScript,
	buildListScript,
	buildProbeRootScript,
	buildReadAllScript,
	buildReadBytesScript,
	buildReadScript,
	buildStatScript,
	computeListRelativePath,
	parseJsonResult,
	resolveRelatedTargetPath,
	resolveWorkspaceTargetPath,
} from "../lib/lab/workspace-fs-scripts.js";

function runBash(script, extraEnv = null) {
	return execFileSync("bash", ["-c", script], {
		encoding: "utf8",
		maxBuffer: 16 * 1024 * 1024,
		env: extraEnv ? { ...process.env, ...extraEnv } : process.env,
	});
}

/* 1. Path mapping: dummy /home/ubuntu prefix → remote macOS & local Principal home */
assert.equal(
	resolveWorkspaceTargetPath({ requestedPath: "", workspaceRoot: "/home/ubuntu", targetRoot: "/Users/alice" }),
	"/Users/alice",
);
assert.equal(
	resolveWorkspaceTargetPath({ requestedPath: "/home/ubuntu", workspaceRoot: "/home/ubuntu", targetRoot: "/Users/alice" }),
	"/Users/alice",
);
assert.equal(
	resolveWorkspaceTargetPath({
		requestedPath: "/home/ubuntu/code/app.py",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice",
	}),
	"/Users/alice/code/app.py",
);
assert.equal(
	resolveWorkspaceTargetPath({
		requestedPath: "uploads/dsh/report.pdf",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/home/m_principal_bf3212b1",
	}),
	"/home/m_principal_bf3212b1/uploads/dsh/report.pdf",
);
assert.equal(
	resolveWorkspaceTargetPath({
		requestedPath: "/Users/alice/Desktop/slides.html",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice",
	}),
	"/Users/alice/Desktop/slides.html",
);
assert.equal(
	computeListRelativePath({
		requestedPath: "/home/ubuntu/code/sub",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice",
	}),
	"code/sub",
);
assert.equal(
	resolveRelatedTargetPath({
		baseFilePath: "/home/ubuntu/docs/readme.md",
		relativePath: "./img/pic.png",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice",
	}),
	"/Users/alice/docs/img/pic.png",
);
assert.throws(
	() =>
		resolveWorkspaceTargetPath({
			requestedPath: "../../etc/passwd",
			workspaceRoot: "/home/ubuntu",
			targetRoot: "/home/m_principal_bf3212b1",
		}),
	(err) => err?.code === "PATH_ESCAPE",
);
assert.throws(
	() =>
		resolveWorkspaceTargetPath({
			requestedPath: "/home/ubuntu/../../etc/passwd",
			workspaceRoot: "/home/ubuntu",
			targetRoot: "/Users/alice",
		}),
	(err) => err?.code === "PATH_ESCAPE",
);
assert.equal(
	resolveWorkspaceTargetPath({
		requestedPath: "~/.macchiato/scratch/draft_notes.md",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice/projects/app",
	}),
	"~/.macchiato/scratch/draft_notes.md",
);
assert.equal(
	resolveWorkspaceTargetPath({
		requestedPath: "/home/ubuntu/~/.macchiato/scratch/draft_notes.md",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice/projects/app",
	}),
	"~/.macchiato/scratch/draft_notes.md",
);
assert.equal(
	resolveRelatedTargetPath({
		baseFilePath: "/home/ubuntu/~/.macchiato/docs/readme.md",
		relativePath: "./img/pic.png",
		workspaceRoot: "/home/ubuntu",
		targetRoot: "/Users/alice/projects/app",
	}),
	"~/.macchiato/docs/img/pic.png",
);
assert.throws(
	() =>
		resolveWorkspaceTargetPath({
			requestedPath: "~/../etc/passwd",
			workspaceRoot: "/home/ubuntu",
			targetRoot: "/Users/alice",
		}),
	(err) => err?.code === "PATH_ESCAPE",
);
assert.throws(
	() =>
		resolveWorkspaceTargetPath({
			requestedPath: "/home/ubuntu/~/../etc/passwd",
			workspaceRoot: "/home/ubuntu",
			targetRoot: "/Users/alice",
		}),
	(err) => err?.code === "PATH_ESCAPE",
);
assert.throws(
	() =>
		resolveRelatedTargetPath({
			baseFilePath: "~/.macchiato/docs/readme.md",
			relativePath: "../../../etc/passwd",
			workspaceRoot: "/home/ubuntu",
			targetRoot: "/Users/alice",
		}),
	(err) => err?.code === "PATH_ESCAPE",
);

/* 2. Real python3 script execution against temp fixture */
const root = mkdtempSync(join(tmpdir(), "dsh-ws-fs-"));
try {
	mkdirSync(join(root, "alpha-dir"));
	const trickyName = `测试 "quote" 'single' file.txt`;
	writeFileSync(join(root, trickyName), "line1\nline2\nline3\nline4\n", "utf8");
	writeFileSync(join(root, "sample.bin"), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x00, 0x01, 0x02]));
	writeFileSync(join(root, "big.dat"), Buffer.alloc(4096, 0x41));
	symlinkSync(join(root, "does-not-exist"), join(root, "broken-link"));

	const probed = parseJsonResult(runBash(buildProbeRootScript()));
	assert.equal(probed.ok, true);
	assert.ok(probed.root.startsWith("/"));

	const listed = parseJsonResult(runBash(buildListScript(root, 100)));
	assert.equal(listed.ok, true);
	assert.equal(listed.truncated, false);
	assert.equal(listed.entries[0].name, "alpha-dir");
	assert.equal(listed.entries[0].type, "directory");
	const tricky = listed.entries.find((e) => e.name === trickyName);
	assert.equal(tricky?.type, "file");
	const broken = listed.entries.find((e) => e.name === "broken-link");
	assert.equal(broken?.type, "other");

	const page = parseJsonResult(runBash(buildReadScript(join(root, trickyName), 2, 2, 1024 * 1024)));
	assert.equal(page.ok, true);
	assert.equal(Buffer.from(page.textB64, "base64").toString("utf8"), "line2\nline3");
	assert.equal(page.lines, 2);
	assert.equal(page.eof, false);

	const binText = parseJsonResult(runBash(buildReadScript(join(root, "sample.bin"), 1, 10, 1024 * 1024)));
	assert.equal(binText.ok, false);
	assert.equal(binText.code, "not_text");

	const slice = parseJsonResult(runBash(buildReadBytesScript(join(root, "sample.bin"), 1, 3)));
	assert.equal(slice.ok, true);
	assert.deepEqual(Buffer.from(slice.data, "base64"), Buffer.from([0x50, 0x4e, 0x47]));
	assert.equal(slice.eof, false);

	const tooBig = parseJsonResult(runBash(buildReadAllScript(join(root, "big.dat"), 1024)));
	assert.equal(tooBig.ok, false);
	assert.equal(tooBig.code, "too_large");

	const full = parseJsonResult(runBash(buildReadAllScript(join(root, "sample.bin"), 1024)));
	assert.equal(full.ok, true);
	assert.equal(Buffer.from(full.data, "base64").length, 7);

	const stOk = parseJsonResult(runBash(buildStatScript(join(root, trickyName))));
	assert.equal(stOk.ok, true);
	assert.ok(stOk.size > 0);

	const stBroken = parseJsonResult(runBash(buildStatScript(join(root, "broken-link"))));
	assert.equal(stBroken.ok, false);
	assert.equal(stBroken.code, "missing");

	/* Home-relative ~/ path expands against target HOME */
	mkdirSync(join(root, ".macchiato", "scratch"), { recursive: true });
	writeFileSync(join(root, ".macchiato", "scratch", "note.md"), "hello from home\n", "utf8");
	const homeRead = parseJsonResult(
		runBash(buildReadScript("~/.macchiato/scratch/note.md", 1, 10, 1024 * 1024), { HOME: root }),
	);
	assert.equal(homeRead.ok, true);
	assert.equal(homeRead.absolutePath, join(root, ".macchiato", "scratch", "note.md"));
	assert.equal(Buffer.from(homeRead.textB64, "base64").toString("utf8"), "hello from home");

	/* Suffix search fallback (buildFindScript): unique / ambiguous / depth / missing root */
	const deepDir = join(root, "wfpp", "cwp_rt", "serving", "dynamic", "coordinator");
	mkdirSync(deepDir, { recursive: true });
	const suffixTarget = join(deepDir, "offload_controller.py");
	writeFileSync(suffixTarget, "x = 1\n", "utf8");
	const suffixFound = parseJsonResult(
		runBash(buildFindScript(root, "serving/dynamic/coordinator/offload_controller.py", 8, 3000)),
	);
	assert.equal(suffixFound.ok, true);
	assert.deepEqual(suffixFound.matches, [suffixTarget]);
	assert.equal(suffixFound.truncated, false);

	const tooDeep = join(root, "deep-a", "deep-b", "deep-c", "deep-d", "deep-e", "deep-f", "deep-g", "too_deep_unique.py");
	mkdirSync(join(root, "deep-a", "deep-b", "deep-c", "deep-d", "deep-e", "deep-f", "deep-g"), { recursive: true });
	writeFileSync(tooDeep, "deep\n", "utf8");
	const deepMiss = parseJsonResult(runBash(buildFindScript(root, "deep-d/deep-e/deep-f/deep-g/too_deep_unique.py", 6, 3000)));
	assert.equal(deepMiss.ok, true);
	assert.deepEqual(deepMiss.matches, []);

	const dupA = join(root, "tree-a", "mod", "dup_name_unique.py");
	const dupB = join(root, "tree-b", "mod", "dup_name_unique.py");
	mkdirSync(join(root, "tree-a", "mod"), { recursive: true });
	mkdirSync(join(root, "tree-b", "mod"), { recursive: true });
	writeFileSync(dupA, "a\n", "utf8");
	writeFileSync(dupB, "b\n", "utf8");
	const ambiguous = parseJsonResult(runBash(buildFindScript(root, "mod/dup_name_unique.py", 8, 3000)));
	assert.equal(ambiguous.ok, true);
	assert.equal(ambiguous.matches.length, 2);
	assert.deepEqual([...ambiguous.matches].sort(), [dupA, dupB].sort());

	const missingRoot = parseJsonResult(runBash(buildFindScript(join(root, "no-such-root"), "a/b.py", 8, 1000)));
	assert.equal(missingRoot.ok, false);
	assert.equal(missingRoot.code, "not_found");

	/* Preamble noise tolerance */
	assert.deepEqual(parseJsonResult("Welcome banner\n{\"ok\":true,\"x\":1}\n"), { ok: true, x: 1 });

	/* remote-fs connection pool helpers: local signature ignores path; retireChannel drains in-flight work */
	const { channelSignature, retireChannel } = await import("../lib/lab/remote-fs.js");
	assert.equal(
		channelSignature({ externalId: "u1", pinnedThreadId: "t1", login: "", path: "" }),
		channelSignature({ externalId: "u1", pinnedThreadId: "t1", login: "", path: "/home/m_principal_bf3212b1" }),
	);
	assert.notEqual(
		channelSignature({ externalId: "u1", pinnedThreadId: "t1", login: "macbook", path: "/Users/alice" }),
		channelSignature({ externalId: "u1", pinnedThreadId: "t1", login: "macbook", path: "/Users/alice/Codes" }),
	);
	assert.notEqual(
		channelSignature({ externalId: "u1", pinnedThreadId: "t1", login: "macbook", path: "/Users/alice" }),
		channelSignature({ externalId: "u1", pinnedThreadId: "t1", login: "sii", path: "/Users/alice" }),
	);
	let closed = false;
	let releaseWork;
	const work = new Promise((resolve) => {
		releaseWork = resolve;
	});
	retireChannel({
		link: { closed: false },
		chain: work,
		close() {
			closed = true;
		},
	});
	await Promise.resolve();
	assert.equal(closed, false, "retireChannel must not kill an in-flight request before chain drains");
	releaseWork();
	await new Promise((r) => setTimeout(r, 10));
	assert.equal(closed, true, "retireChannel should close socket once chain drains");

	/* 3. Unpinned blank draft session must NOT fall back to Main Thread via sessionChannel; pin changes fire listener */
	const dshHome = mkdtempSync(join(tmpdir(), "dsh-ws-pin-"));
	const prevHome = process.env.DSH_HOME;
	const prevMode = process.env.LAB_MBOT_MODE;
	process.env.DSH_HOME = dshHome;
	delete process.env.LAB_MBOT_MODE;
	try {
		const { sessionChannel } = await import("../lib/lab/remote-fs.js");
		const { clearPinnedThread, onPinnedThreadChange, setPinnedThread } = await import("../lib/lab/config.js");

		await assert.rejects(
			() => sessionChannel({ key: "session-blank-draft", login: "", path: "" }),
			(err) => err?.code === "WORKSPACE_NO_THREAD",
			"unpinned blank draft session must fail fast with WORKSPACE_NO_THREAD instead of borrowing active Main Thread",
		);

		const events = [];
		const unsub = onPinnedThreadChange((sid, tid) => events.push([sid, tid]));
		try {
			assert.equal(setPinnedThread("session-blank-draft", "t_new_1", { ownerRef: "p_test" }), true);
			assert.equal(setPinnedThread("session-blank-draft", "t_new_1", { ownerRef: "p_test" }), true);
			assert.equal(setPinnedThread("session-blank-draft", "t_new_2", { ownerRef: "p_test" }), true);
			assert.equal(clearPinnedThread("session-blank-draft"), true);
		} finally {
			unsub();
		}
		assert.deepEqual(events, [
			["session-blank-draft", "t_new_1"],
			["session-blank-draft", "t_new_2"],
			["session-blank-draft", ""],
		]);
	} finally {
		if (prevHome === undefined) delete process.env.DSH_HOME;
		else process.env.DSH_HOME = prevHome;
		if (prevMode === undefined) delete process.env.LAB_MBOT_MODE;
		else process.env.LAB_MBOT_MODE = prevMode;
		rmSync(dshHome, { recursive: true, force: true });
	}

	console.log("smoke-workspace-files: PASS");
} finally {
	rmSync(root, { recursive: true, force: true });
}
