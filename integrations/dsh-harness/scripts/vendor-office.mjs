#!/usr/bin/env node
/**
 * vendor-office.mjs — 拉取固定版本的纯前端 Office 预览库浏览器 UMD 产物，
 * 复制到 `lib/vendor-office/` 并生成 `manifest.json`（含 SHA-256 校验）。
 *
 * 生成的产物位于 `.gitignore` 忽略目录，安装时由 `scripts/install.mjs` 随包复制到
 * `~/.dsh/profiles/<profile>/node_modules/@lab/dsh-agent-mbot/lib/vendor-office/`，
 * 再由 `web-auth.js` 按需经 `/mbot-auth/office-vendor/<file>` 提供给浏览器懒加载。
 *
 * 用法：
 *   node scripts/vendor-office.mjs          # 下载/生成 lib/vendor-office/
 *   node scripts/vendor-office.mjs --check  # 校验本地产物完整性
 */
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, "..");
const OUT_DIR = join(ROOT, "lib", "vendor-office");
const MANIFEST_PATH = join(OUT_DIR, "manifest.json");

const SPECS = [
	{
		pkg: "jszip",
		version: "3.10.2",
		srcRel: "dist/jszip.min.js",
		outName: "jszip.min.js",
		license: "MIT",
	},
	{
		pkg: "docx-preview",
		version: "0.4.1",
		srcRel: "dist/docx-preview.min.js",
		outName: "docx-preview.min.js",
		license: "Apache-2.0",
	},
	{
		pkg: "xlsx",
		version: "0.18.5",
		srcRel: "dist/xlsx.full.min.js",
		outName: "xlsx.full.min.js",
		license: "Apache-2.0",
	},
	{
		pkg: "pptx-preview",
		version: "1.0.7",
		srcRel: "dist/pptx-preview.umd.js",
		outName: "pptx-preview.umd.js",
		license: "ISC",
	},
];

function sha256File(filePath) {
	return createHash("sha256").update(readFileSync(filePath)).digest("hex");
}

function checkExisting() {
	if (!existsSync(MANIFEST_PATH)) {
		return { ok: false, reason: "缺少 lib/vendor-office/manifest.json" };
	}
	let manifest;
	try {
		manifest = JSON.parse(readFileSync(MANIFEST_PATH, "utf8"));
	} catch (error) {
		return { ok: false, reason: `manifest.json 解析失败：${error.message}` };
	}
	for (const spec of SPECS) {
		const target = join(OUT_DIR, spec.outName);
		const entry = manifest?.files?.[spec.outName];
		if (!existsSync(target) || !entry) {
			return { ok: false, reason: `缺少 ${spec.outName}` };
		}
		if (entry.version !== spec.version) {
			return { ok: false, reason: `${spec.outName} 版本不匹配（期望 ${spec.version}，当前 ${entry.version}）` };
		}
		const actualHash = sha256File(target);
		if (actualHash !== entry.sha256) {
			return { ok: false, reason: `${spec.outName} 校验和不匹配` };
		}
	}
	return { ok: true, manifest };
}

if (process.argv.includes("--check")) {
	const res = checkExisting();
	if (!res.ok) {
		console.error(`vendor-office 校验失败：${res.reason}`);
		process.exit(1);
	}
	console.log(`vendor-office 校验通过（${SPECS.length} 个文件就绪）`);
	process.exit(0);
}

/* 若本地已有匹配的产物且未传 --force，则直接复用避免重复联网。 */
if (!process.argv.includes("--force") && checkExisting().ok) {
	console.log(`lib/vendor-office 已就绪（跳过重复下载，使用 --force 可重新拉取）`);
	process.exit(0);
}

const workDir = mkdtempSync(join(tmpdir(), "mbot-vendor-office-"));
try {
	writeFileSync(join(workDir, "package.json"), JSON.stringify({ name: "office-vendor-tmp", private: true }) + "\n");
	const pkgArgs = SPECS.map((s) => `${s.pkg}@${s.version}`);
	console.log(`正在拉取 Office 前端预览依赖：${pkgArgs.join(", ")}`);
	const installed = spawnSync("npm", ["install", "--no-audit", "--no-fund", "--ignore-scripts", ...pkgArgs], {
		cwd: workDir,
		stdio: "inherit",
	});
	if (installed.status !== 0) {
		console.error(`npm install 失败（exit=${installed.status}）`);
		process.exit(installed.status || 1);
	}

	rmSync(OUT_DIR, { recursive: true, force: true });
	mkdirSync(OUT_DIR, { recursive: true });

	const filesMeta = {};
	let totalBytes = 0;
	for (const spec of SPECS) {
		const srcPath = join(workDir, "node_modules", spec.pkg, spec.srcRel);
		if (!existsSync(srcPath)) {
			console.error(`未找到包内构建产物：${srcPath}`);
			process.exit(1);
		}
		const dstPath = join(OUT_DIR, spec.outName);
		cpSync(srcPath, dstPath);
		const size = statSync(dstPath).size;
		totalBytes += size;
		filesMeta[spec.outName] = {
			package: spec.pkg,
			version: spec.version,
			license: spec.license,
			size,
			sha256: sha256File(dstPath),
		};
	}

	const manifest = {
		generatedAt: new Date().toISOString(),
		files: filesMeta,
	};
	writeFileSync(MANIFEST_PATH, JSON.stringify(manifest, null, 2) + "\n");
	console.log(
		`已生成 lib/vendor-office（${SPECS.length} 个文件，共 ${(totalBytes / 1024).toFixed(1)} KB）`,
	);
} finally {
	rmSync(workDir, { recursive: true, force: true });
}
