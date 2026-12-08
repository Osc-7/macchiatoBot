/**
 * Office 纯前端预览器静态资产白名单与路径解析。
 *
 * 严格限制可由 `/mbot-auth/office-vendor/<file>` 提供的文件名，避免路径穿越或读取任意包内文件。
 */
import { join } from "node:path";

export const OFFICE_VENDOR_ALLOWLIST = Object.freeze({
	"jszip.min.js": "application/javascript; charset=utf-8",
	"docx-preview.min.js": "application/javascript; charset=utf-8",
	"xlsx.full.min.js": "application/javascript; charset=utf-8",
	"pptx-preview.umd.js": "application/javascript; charset=utf-8",
});

/**
 * 校验并解析 Office vendor 资产路径；不在白名单内的名称统一返回 `null`。
 */
export function resolveOfficeVendorAsset(rawName, vendorDir) {
	const name = String(rawName ?? "").trim();
	if (!name || name.includes("/") || name.includes("\\") || name.includes("..")) {
		return null;
	}
	const contentType = OFFICE_VENDOR_ALLOWLIST[name];
	if (!contentType) return null;
	return {
		fileName: name,
		contentType,
		filePath: vendorDir ? join(vendorDir, name) : name,
	};
}
