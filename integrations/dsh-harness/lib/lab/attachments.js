/**
 * DSH 用户消息附件桥：将前端上传的 `file` / `image` 块中转并交给 daemon `metadata.content_items`。
 *
 * 为什么需要中转：
 *   DSH 附件默认存在 `~/.dsh/attachments`（目录权限 0700，属主为运行 DSH 的用户）；
 *   macchiatoBot daemon 执行工具时可能切换到独立的 Principal OS 用户（如 `m_principal_*`）或远程 worker。
 *   因此本模块先把本轮用户消息中的附件拷到 `/tmp/macchiato_dsh_uploads/<session>/`（0644 可读），
 *   再打上 `stage_to_workspace: true` 交给 daemon，由 `core_gateway` 落盘到对应 Principal 工作区
 *   并在远程工作区激活时自动同步到 `.macchiato/inbox/`。
 */
import { createHash } from "node:crypto";
import { chmodSync, copyFileSync, existsSync, mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { extname, join } from "node:path";
import { isUserInput } from "./text.js";

const DEFAULT_STAGE_ROOT = join(tmpdir(), "macchiato_dsh_uploads");

const MIME_BY_EXT = {
	".html": "text/html",
	".htm": "text/html",
	".css": "text/css",
	".js": "application/javascript",
	".mjs": "application/javascript",
	".ts": "text/typescript",
	".tsx": "text/typescript",
	".jsx": "text/javascript",
	".json": "application/json",
	".md": "text/markdown",
	".markdown": "text/markdown",
	".txt": "text/plain",
	".csv": "text/csv",
	".tsv": "text/tab-separated-values",
	".yaml": "application/yaml",
	".yml": "application/yaml",
	".xml": "application/xml",
	".py": "text/x-python",
	".sh": "text/x-shellscript",
	".sql": "application/sql",
	".pdf": "application/pdf",
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".webp": "image/webp",
	".gif": "image/gif",
	".svg": "image/svg+xml",
	".zip": "application/zip",
};

const EXT_BY_MIME = {
	"image/png": ".png",
	"image/jpeg": ".jpg",
	"image/webp": ".webp",
	"image/gif": ".gif",
};

export function guessMimeType(filename, fallback = "application/octet-stream") {
	const ext = extname(String(filename ?? "")).toLowerCase();
	return MIME_BY_EXT[ext] || fallback;
}

function sanitizeFileName(name, fallback = "attachment.bin") {
	const base = String(name ?? "")
		.split(/[/\\]/)
		.pop()
		?.trim();
	const cleaned = (base || fallback).replace(/[^a-zA-Z0-9._+-]+/g, "_").replace(/^[._]+|[._]+$/g, "");
	return (cleaned && cleaned !== "." && cleaned !== ".." ? cleaned : fallback).slice(0, 160);
}

/** 安全从 agent 上下文读取 DSH 的 `attachments` 服务。 */
export function attachmentsServiceOf(agent) {
	const candidates = [agent?.ctx, agent?.loopCtx, agent?.ctx?.root];
	for (const ctx of candidates) {
		if (!ctx) continue;
		try {
			const direct = ctx.attachments;
			if (direct && (typeof direct.fileHostPath === "function" || typeof direct.readImage === "function")) {
				return direct;
			}
		} catch {
			/* 未注入，继续走 reflect */
		}
		try {
			const reflected = ctx.reflect?.get?.("attachments", false);
			if (reflected && (typeof reflected.fileHostPath === "function" || typeof reflected.readImage === "function")) {
				return reflected;
			}
		} catch {
			/* ignore */
		}
	}
	return null;
}

/** 从本轮用户输入消息中提取全部 `file` 与 `image` 内容块。 */
export function extractAttachmentBlocks(messages) {
	const list = Array.isArray(messages) ? messages : [];
	const userMessages = list.filter(isUserInput);
	const source = userMessages.length > 0 ? userMessages : list;
	const blocks = [];
	const seen = new Set();
	for (const message of source) {
		const content = message?.content;
		if (!Array.isArray(content)) continue;
		for (const block of content) {
			if (!block || (block.type !== "file" && block.type !== "image")) continue;
			const ref = block.attachment;
			if (!ref || typeof ref !== "object") continue;
			const key = `${block.type}:${String(ref.attachmentId || ref.name || "")}`;
			if (seen.has(key)) continue;
			seen.add(key);
			blocks.push({ type: block.type, ref });
		}
	}
	return blocks;
}

async function readStreamToBuffer(iterable) {
	const chunks = [];
	for await (const chunk of iterable) {
		chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
	}
	return Buffer.concat(chunks);
}

/** 将本轮用户上传的附件写入中转目录，返回可传入 `run_turn_stream.metadata.content_items` 的列表。 */
export async function stageDshAttachments({
	agent,
	messages,
	sessionId = "",
	stageRoot = DEFAULT_STAGE_ROOT,
	log = () => {},
}) {
	const blocks = extractAttachmentBlocks(messages);
	if (blocks.length === 0) return { contentItems: [], labels: [] };

	const service = attachmentsServiceOf(agent);
	if (!service) {
		log("attachments: 取不到 DSH attachments 服务，跳过附件转发");
		return { contentItems: [], labels: [] };
	}

	const sessionBucket = createHash("sha1")
		.update(String(sessionId || "default"))
		.digest("hex")
		.slice(0, 12);
	const stageDir = join(stageRoot, sessionBucket);
	mkdirSync(stageRoot, { recursive: true, mode: 0o755 });
	try {
		chmodSync(stageRoot, 0o755);
	} catch {
		/* ignore */
	}
	mkdirSync(stageDir, { recursive: true, mode: 0o755 });
	try {
		chmodSync(stageDir, 0o755);
	} catch {
		/* ignore */
	}

	const contentItems = [];
	const labels = [];

	for (const { type, ref } of blocks) {
		const idPrefix = String(ref.attachmentId || "")
			.replace(/[^a-zA-Z0-9_-]/g, "")
			.slice(0, 10) || createHash("sha1").update(JSON.stringify(ref)).digest("hex").slice(0, 10);

		try {
			if (type === "file") {
				const displayName = String(ref.name || "attachment.bin").trim() || "attachment.bin";
				const safeName = sanitizeFileName(displayName, "attachment.bin");
				const stagedPath = join(stageDir, `${idPrefix}_${safeName}`);
				const hostPath = typeof service.fileHostPath === "function" ? service.fileHostPath(ref) : undefined;
				if (hostPath && existsSync(hostPath)) {
					copyFileSync(hostPath, stagedPath);
				} else if (typeof service.readFileStream === "function") {
					const bytes = await readStreamToBuffer(service.readFileStream(ref));
					writeFileSync(stagedPath, bytes);
				} else {
					log(`attachments: 无法读取文件附件 ${displayName}`);
					continue;
				}
				try {
					chmodSync(stagedPath, 0o644);
				} catch {
					/* ignore */
				}
				contentItems.push({
					type: "user_file",
					path: stagedPath,
					name: displayName,
					mime_type: guessMimeType(displayName),
					stage_to_workspace: true,
				});
				labels.push(displayName);
				continue;
			}

			if (type === "image") {
				const mediaType = String(ref.mediaType || "image/png").trim() || "image/png";
				const ext = EXT_BY_MIME[mediaType] || ".png";
				const displayName = String(ref.name || `image_${idPrefix}${ext}`).trim() || `image_${idPrefix}${ext}`;
				const safeName = sanitizeFileName(displayName, `image_${idPrefix}${ext}`);
				const stagedPath = join(stageDir, `${idPrefix}_${safeName}`);
				const hostPath = typeof service.imageHostPath === "function" ? service.imageHostPath(ref) : undefined;
				if (hostPath && existsSync(hostPath)) {
					copyFileSync(hostPath, stagedPath);
				} else if (typeof service.readImage === "function") {
					const stored = await service.readImage(ref);
					writeFileSync(stagedPath, Buffer.from(stored.data));
				} else {
					log(`attachments: 无法读取图片附件 ${displayName}`);
					continue;
				}
				try {
					chmodSync(stagedPath, 0o644);
				} catch {
					/* ignore */
				}
				contentItems.push({
					type: "media_ref",
					media_type: "image",
					path: stagedPath,
					name: displayName,
					mime_type: mediaType,
					stage_to_workspace: true,
				});
				labels.push(displayName);
			}
		} catch (error) {
			log(`attachments: 处理附件失败（${String(ref.name || ref.attachmentId || type)}）：${String(error?.message || error)}`);
		}
	}

	return { contentItems, labels };
}
