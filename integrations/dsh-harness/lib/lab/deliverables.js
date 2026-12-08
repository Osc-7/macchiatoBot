/**
 * 将 daemon 回合末尾的 `result.attachments` 整理为 DSH 原生 `deliverables/presented`
 * 事件文件列表（与外链回退 Markdown），并在远程工作区场景把 daemon 拉取到云端临时
 * 缓存目录的 blob 路径还原为本回合 `attach_*` 工具请求的真实远程路径。
 *
 * 刻意不依赖 `@deepseek-ai/*`，便于独立单测。
 */
import { createHash } from "node:crypto";

const HTTP_URL_RE = /^https?:\/\//i;
const REMOTE_CACHE_RE = /(?:^|\/)(?:macchiato_remote_media_\d+|remote_media)\//;
const CACHE_HASH_RE = /-([0-9a-f]{10})(\.[^./\\]+)?$/i;

/** 提取路径末段文件名（兼容 `/` 与 `\`）。 */
export function pathBasename(filePath) {
	const text = String(filePath ?? "").trim();
	if (!text) return "";
	const at = Math.max(text.lastIndexOf("/"), text.lastIndexOf("\\"));
	return at === -1 ? text : text.slice(at + 1);
}

function hasExtension(name) {
	const dot = name.lastIndexOf(".");
	return dot > 0 && dot < name.length - 1;
}

function parseArgsObject(rawArgs) {
	if (rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs)) return rawArgs;
	if (typeof rawArgs !== "string" || !rawArgs.trim()) return null;
	try {
		const parsed = JSON.parse(rawArgs);
		return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
	} catch {
		return null;
	}
}

function normalizeCandidatePath(value) {
	if (typeof value !== "string") return "";
	const trimmed = value.trim();
	if (!trimmed || HTTP_URL_RE.test(trimmed)) return "";
	return trimmed;
}

/**
 * 从 mbot 附件工具调用参数中提取请求的原始工作区路径。
 * 用于远程工作区（如 macbook / sii）把云端 `macchiato_remote_media_*` 缓存路径还原为真实路径。
 */
export function extractAttachToolPaths(toolName, rawArgs) {
	const args = parseArgsObject(rawArgs);
	if (!args) return [];
	const found = [];
	const push = (val) => {
		const normalized = normalizeCandidatePath(val);
		if (normalized) found.push(normalized);
	};
	switch (toolName) {
		case "attach_image_to_reply":
			push(args.image_path);
			break;
		case "attach_file_to_reply":
			push(args.file_path);
			break;
		case "attach_media":
			push(args.path);
			if (Array.isArray(args.paths)) {
				for (const item of args.paths) push(item);
			}
			break;
		default:
			break;
	}
	return [...new Set(found)];
}

/** 判断路径是否指向 daemon 拉取远程附件后的本机临时缓存目录。 */
export function isRemoteMediaCachePath(filePath, customCacheDir = process.env.MACCHIATO_REMOTE_MEDIA_DIR || "") {
	const normalized = String(filePath ?? "").trim().replaceAll("\\", "/");
	if (!normalized) return false;
	const custom = String(customCacheDir || "").trim().replaceAll("\\", "/").replace(/\/+$/, "");
	if (custom && (normalized === custom || normalized.startsWith(`${custom}/`))) return true;
	return REMOTE_CACHE_RE.test(normalized);
}

function sha1Prefix10(rel) {
	return createHash("sha1").update(String(rel), "utf8").digest("hex").slice(0, 10);
}

function normalizeRelForDigest(candidate) {
	return String(candidate ?? "")
		.trim()
		.replaceAll("\\", "/")
		.replace(/^(?:\.\/)+/, "")
		.replace(/^\/+/, "");
}

/**
 * 从本回合成功执行的 `attach_*` 请求路径池中按 FIFO 认领最匹配的原始路径：
 *   1) 若缓存文件名带 `_remote_media_cache_name` 的 10 位 sha1 摘要，优先精确匹配摘要；
 *   2) 否则按文件名（`file_name` 或去掉摘要后缀的缓存名）顺序匹配。
 */
function claimRequestedPath(pool, { cachePath = "", label = "" }) {
	if (pool.length === 0) return "";
	const cacheBase = pathBasename(cachePath);
	const hashMatch = cacheBase ? cacheBase.match(CACHE_HASH_RE) : null;
	if (hashMatch) {
		const digest = hashMatch[1].toLowerCase();
		const idx = pool.findIndex((item) => {
			const clean = String(item).trim().replaceAll("\\", "/");
			return (
				sha1Prefix10(clean) === digest ||
				sha1Prefix10(normalizeRelForDigest(clean)) === digest
			);
		});
		if (idx !== -1) return pool.splice(idx, 1)[0];
	}

	const expectedNames = [];
	if (label) expectedNames.push(pathBasename(label));
	if (hashMatch) {
		const stem = cacheBase.slice(0, cacheBase.length - hashMatch[0].length);
		const ext = hashMatch[2] || "";
		if (stem) expectedNames.push(`${stem}${ext}`);
	} else if (cacheBase) {
		expectedNames.push(cacheBase);
	}

	for (const wanted of expectedNames) {
		const idx = pool.findIndex((item) => pathBasename(item) === wanted);
		if (idx !== -1) return pool.splice(idx, 1)[0];
	}
	return "";
}

function escapeMarkdownLinkLabel(text) {
	return String(text ?? "").replaceAll("\\", "\\\\").replaceAll("[", "\\[").replaceAll("]", "\\]");
}

/**
 * 把 daemon `final.result.attachments` 拆分为：
 *   - `presented`: 写入 DSH `deliverables/presented` 事件的 `{ path, description? }[]`
 *   - `fallbackLines`: 无法在工作区侧栏打开的外链/纯内联附件 Markdown 列表行
 */
export function partitionReplyAttachments(
	attachments,
	{ requestedPaths = [], customCacheDir = process.env.MACCHIATO_REMOTE_MEDIA_DIR || "" } = {},
) {
	const list = Array.isArray(attachments) ? attachments : [];
	const pool = Array.isArray(requestedPaths)
		? requestedPaths.map((p) => normalizeCandidatePath(p)).filter(Boolean)
		: [];
	const presented = [];
	const seenPaths = new Set();
	const fallbackLines = [];

	for (const att of list) {
		if (!att || typeof att !== "object") continue;
		const kind = String(att.type || "file").trim() || "file";
		const label = String(att.file_name || att.name || "").trim();
		const explicitDesc = String(att.description || att.caption || "").trim();
		const rawWorkspacePath = String(att.workspace_path || "").trim();
		const rawPath = String(att.path || "").trim();
		const rawUrl = String(att.url || "").trim();

		let effectivePath = "";
		if (rawWorkspacePath && !HTTP_URL_RE.test(rawWorkspacePath)) {
			effectivePath = rawWorkspacePath;
		} else if (rawPath && !HTTP_URL_RE.test(rawPath)) {
			if (isRemoteMediaCachePath(rawPath, customCacheDir)) {
				effectivePath = claimRequestedPath(pool, { cachePath: rawPath, label });
			} else {
				effectivePath = rawPath;
			}
		} else if (!rawPath && !rawUrl && typeof att.content_base64 === "string" && att.content_base64.length > 0) {
			effectivePath = claimRequestedPath(pool, { label });
		}

		if (effectivePath) {
			if (seenPaths.has(effectivePath)) continue;
			seenPaths.add(effectivePath);
			const base = pathBasename(effectivePath);
			let description = explicitDesc;
			if (!description && label && label !== base) {
				description = label;
			} else if (!description && !hasExtension(base) && kind === "image") {
				description = "图片";
			}
			presented.push(description ? { path: effectivePath, description } : { path: effectivePath });
			continue;
		}

		const url = HTTP_URL_RE.test(rawUrl) ? rawUrl : HTTP_URL_RE.test(rawPath) ? rawPath : "";
		if (url) {
			fallbackLines.push(`- [${escapeMarkdownLinkLabel(label || url)}](${url})`);
			continue;
		}
		if (label) {
			fallbackLines.push(`- [${kind}] ${label}`);
		}
	}

	return { presented, fallbackLines };
}
