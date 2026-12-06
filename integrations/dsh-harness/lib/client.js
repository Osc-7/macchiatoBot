/**
 * DSH 客户端插件：
 *   - 默认强制扁平多 Thread 会话视图（不按工作区建文件夹分组）
 *   - 手机端侧栏抽屉与窄屏样式适配
 *   - 长步骤进度计时条
 *   - macchiato HARNESS 品牌标识与隐藏首屏前置工作区选择条
 *
 * （已移除依赖未部署 `lab-pty` / `lab-bridge` 的历史「工作区」与「终端」右侧栏标签，
 *   文件浏览统一由 DSH 官方「工作区文件」+ 宿主侧 `workspace-files.js` 提供。）
 */
/* 在 DSH ui-workspace 读取 localStorage 前：
 *   1. 默认强制切换为「会话」扁平多 Thread 视图（不按工作区建文件夹分组）；
 *   2. 在 `orderBy === "updated"`（非手动排序）下清理冻结的 `__flat_session_order__`，
 *      让 FlatList 每次加载都严格按最近 `updatedAt` 倒序排列。
 */
try {
	if (typeof localStorage !== "undefined") {
		const VIEW_KEY = "dsh.workspace.view.v5";
		const raw = localStorage.getItem(VIEW_KEY);
		const parsed = raw ? JSON.parse(raw) : {};
		const safe = parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
		const orderBy = safe.orderBy === "manual" ? "manual" : "updated";
		const sessionOrderByAccount =
			safe.sessionOrderByAccount && typeof safe.sessionOrderByAccount === "object" && !Array.isArray(safe.sessionOrderByAccount)
				? { ...safe.sessionOrderByAccount }
				: {};
		const sessionUpdatedAtByAccount =
			safe.sessionUpdatedAtByAccount && typeof safe.sessionUpdatedAtByAccount === "object" && !Array.isArray(safe.sessionUpdatedAtByAccount)
				? { ...safe.sessionUpdatedAtByAccount }
				: {};
		let changed = !raw || safe.groupBy !== "flat" || safe.orderBy !== orderBy;
		if (orderBy === "updated") {
			for (const key of ["__flat_session_order__", ""]) {
				if (key in sessionOrderByAccount) {
					delete sessionOrderByAccount[key];
					changed = true;
				}
				if (key in sessionUpdatedAtByAccount) {
					delete sessionUpdatedAtByAccount[key];
					changed = true;
				}
			}
		}
		if (changed) {
			localStorage.setItem(
				VIEW_KEY,
				JSON.stringify({
					groupBy: "flat",
					orderBy,
					groupExpansion:
						safe.groupExpansion && typeof safe.groupExpansion === "object" && !Array.isArray(safe.groupExpansion)
							? safe.groupExpansion
							: {},
					sessionOrderByAccount,
					sessionUpdatedAtByAccount,
				}),
			);
		}
	}
} catch {
	/* ignore storage restrictions */
}

window.__ModuleLoader__.load({
	id: "@lab/dsh-agent-mbot",
	factory: (require) => {
		var module = { exports: {} };
		var exports = module.exports;
		Object.defineProperty(exports, Symbol.toStringTag, { value: "Module" });
		const react = require("react");
		const React = react;
		const jsxRuntime = require("react/jsx-runtime");
		const useEffectSafe = typeof react.useEffect === "function" ? react.useEffect : () => {};
		const useRefSafe = typeof react.useRef === "function" ? react.useRef : (initial) => ({ current: initial });
		let notifyWorkspaceSwitched = null;

		/**
		 * 手机端抽屉：窄屏且侧栏被展开时给 body 加 lab-drawer-open，
		 * 让 CSS 把它变成浮层；点遮罩自动收起。
		 * DSH 的类名带 hash，这里只依赖语义后缀 sidebarCol，用宽度判定展开状态。
		 */
		function setupMobileDrawer() {
			const query = window.matchMedia("(max-width: 640px)");
			const sidebarElement = () => document.querySelector('[class*="sidebarCol"]');

			/*
			 * 不能用「侧栏宽度」判断：CSS 把宽度强制成 330px 之后会永远成立（自反馈）。
			 * 用 DSH 自己的按钮标签：展开时是「收起侧边栏」，收起时是「打开侧边栏」。
			 */
			const isExpanded = () =>
				[...document.querySelectorAll("button")].some((button) =>
					/收起侧边栏|Collapse sidebar/i.test(button.getAttribute("aria-label") || ""),
				);

			const update = () => {
				if (!query.matches) {
					document.body.classList.remove("lab-drawer-open");
					return;
				}
				document.body.classList.toggle("lab-drawer-open", Boolean(sidebarElement()) && isExpanded());
			};

			/* 点抽屉外面就收起 */
			document.addEventListener(
				"click",
				(event) => {
					if (!document.body.classList.contains("lab-drawer-open")) return;
					const element = sidebarElement();
					if (element && element.contains(event.target)) return;
					const collapse = [...document.querySelectorAll("button")].find((button) =>
						/收起侧边栏/.test(button.getAttribute("aria-label") || ""),
					);
					collapse?.click();
				},
				true,
			);

			new MutationObserver(update).observe(document.body, {
				subtree: true,
				childList: true,
				attributes: true,
				attributeFilter: ["class", "style"],
			});
			setInterval(update, 500);
			query.addEventListener("change", update);
			update();
		}


		/* ================================================================
		 * 手机端补充样式（只在窄屏生效，桌面端零影响）
		 * ================================================================ */

		const MOBILE_CSS = `
@media (max-width: 640px) {
	/* 去掉 iOS 点击时的灰色高亮块 */
	* { -webkit-tap-highlight-color: transparent; }

	/* 图标条按钮：36px → 40px，手指更好点 */
	[class*="sidebarCol"] button {
		min-width: 40px;
		min-height: 40px;
	}

	/* 底部安全区：iPhone 的 home indicator 不要压住输入框 */
	body {
		padding-bottom: env(safe-area-inset-bottom);
		overscroll-behavior-y: contain;
	}

	/* 输入框 16px 以上，iOS 才不会在聚焦时自动放大页面 */
	textarea, input[type="text"], [contenteditable="true"] {
		font-size: max(16px, 1em);
	}

	/*
	 * 侧栏展开时改成抽屉。DSH 默认把侧栏当 flex 兄弟，展开后聊天区只剩
	 * ~110px；这里让它脱离文档流浮在上面，主内容保持满宽。
	 */
	body.lab-drawer-open [class*="sidebarCol"] {
		position: fixed;
		top: 0;
		bottom: 0;
		left: 0;
		z-index: 60;
		width: min(86vw, 330px) !important;
		padding-top: env(safe-area-inset-top);
		box-shadow: 0 0 32px rgba(0, 0, 0, 0.45);
	}
	/* 抽屉背后的遮罩：点它收起 */
	body.lab-drawer-open::before {
		content: "";
		position: fixed;
		inset: 0;
		z-index: 55;
		background: rgba(0, 0, 0, 0.35);
	}
}
`;

		/** 只注入一次。 */
		function ensureMobileStyles() {
			if (document.getElementById("lab-mobile-css")) return;
			const style = document.createElement("style");
			style.id = "lab-mobile-css";
			style.textContent = MOBILE_CSS;
			document.head.appendChild(style);
		}

		/* ── 品牌（Logo A · Layered Shot）、扁平多 Thread 首屏与视觉降噪 ── */
		const BRAND_CSS = `
:root {
	--mbot-logo-foam: #d6b89c;
	--mbot-logo-crema: #b46d34;
	--mbot-logo-espresso: #18181b;
	--mbot-ws-bg: rgba(180, 109, 52, 0.09);
	--mbot-ws-border: rgba(180, 109, 52, 0.28);
	--mbot-ws-fg: #8c5122;
}
body[data-ds-dark-theme] {
	--mbot-logo-foam: #f4f4f5;
	--mbot-logo-crema: #d49762;
	--mbot-logo-espresso: #525866;
	--mbot-ws-bg: rgba(212, 151, 98, 0.12);
	--mbot-ws-border: rgba(212, 151, 98, 0.30);
	--mbot-ws-fg: #deb184;
}
[data-slot="sidebar.brand.mark"] > svg:not(.macchiato-mark),
[data-slot="conversation.hero.brand.mark"] > svg:not(.macchiato-mark) { display: none !important; }
[data-slot="sidebar.brand.name"] > svg { display: none !important; }
[class*="heroWorkspaceRow"] { display: none !important; }
[class*="previewBadge"] { display: none !important; }
[class*="callRow"]:empty { display: none !important; }
/* 底部统计条：去掉中圆点「·」，改用极细低对比度竖线分隔并垂直居中，降低视觉抢镜度 */
[class*="_pill"] > [class*="_label"]:has(> [class*="_sep"]) {
	display: inline-flex;
	align-items: center;
}
[class*="_pill"] > [class*="_label"] > [class*="_sep"] {
	font-size: 0 !important;
	line-height: 0;
	overflow: hidden;
	text-indent: 200%;
	white-space: nowrap;
	flex: none;
	display: inline-block;
	width: 1px;
	height: 10px;
	margin: 0 7px;
	vertical-align: middle;
	background: currentColor;
	opacity: 0.24;
}
[class*="_pill"][aria-label*="tok"] {
	opacity: 0.78;
	transition: opacity 0.15s ease;
}
[class*="_pill"][aria-label*="tok"]:hover {
	opacity: 1;
}
[data-files-root] div[data-files-path]:not([data-files-entry])[data-mbot-root] > * { display: none !important; }
[data-files-root] div[data-files-path]:not([data-files-entry])[data-mbot-root]::before {
	content: attr(data-mbot-root);
	display: block;
	overflow: hidden;
	text-overflow: ellipsis;
	white-space: nowrap;
}
/* ── 会话工作区 Tag（侧栏远程胶囊 + 顶部对话标题栏标签，不拼接到标题文本里） ── */
[class*="_crumbCurrent"] {
	max-width: min(460px, 48vw);
}
[class*="_sessionRow"][data-mbot-ws] > [class*="_scheduleIndicator"],
[class*="_sessionRow"][data-mbot-ws] > [class*="_time"],
[class*="_sessionRow"][data-mbot-ws] > [class*="_rowActions"] {
	order: 2;
}
[class*="_sessionRow"][data-mbot-ws]:not([class*="_dropAfter"])::after {
	content: attr(data-mbot-ws);
	order: 1;
	flex: none;
	box-sizing: border-box;
	display: inline-block;
	height: 17px;
	max-width: 68px;
	padding: 0 5px;
	margin-right: 6px;
	border-radius: 4px;
	border: 0.5px solid var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 10px;
	font-weight: 500;
	line-height: 16px;
	letter-spacing: -0.01em;
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
[class*="_sessionRow"][data-mbot-ws][data-mbot-ws-offline="true"]:not([class*="_dropAfter"])::after {
	border-color: var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	opacity: 0.8;
}
[class*="_hoverTitle"][data-mbot-ws]::after {
	content: attr(data-mbot-ws);
	display: inline-block;
	box-sizing: border-box;
	margin-left: 6px;
	padding: 0 5px;
	height: 17px;
	line-height: 16px;
	vertical-align: 1px;
	border-radius: 4px;
	border: 0.5px solid rgba(212, 151, 98, 0.38);
	background: rgba(212, 151, 98, 0.18);
	color: #e6ba8e;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 10.5px;
	font-weight: 500;
	letter-spacing: -0.01em;
	white-space: nowrap;
}
.mbot-ws-header-tag {
	box-sizing: border-box;
	display: inline-flex;
	align-items: center;
	gap: 5px;
	height: 22px;
	max-width: 180px;
	padding: 0 8px 0 6px;
	border-radius: 6px;
	border: 0.5px solid var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-size: 11.5px;
	font-weight: 500;
	line-height: 1;
	white-space: nowrap;
	user-select: none;
	cursor: default;
}
.mbot-ws-header-tag > svg {
	flex: none;
	opacity: 0.88;
}
.mbot-ws-header-tag[data-kind="remote"] .mbot-ws-header-name {
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 11px;
	letter-spacing: -0.01em;
}
.mbot-ws-header-name {
	min-width: 0;
	overflow: hidden;
	text-overflow: ellipsis;
	white-space: nowrap;
}
.mbot-ws-header-state {
	flex: none;
	font-size: 10px;
	opacity: 0.78;
}
.mbot-ws-header-tag[data-offline="true"] {
	border-color: var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
}
.mbot-ws-header-tag[data-kind="local"] {
	border-color: var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font-weight: 400;
}
@media (max-width: 640px) {
	[class*="_crumbCurrent"] { max-width: 44vw; }
	.mbot-ws-header-tag { max-width: 112px; padding: 0 6px 0 5px; gap: 4px; }
	.mbot-ws-header-tag[data-kind="local"] { display: none; }
}
.macchiato-mark { display: block; flex: none; }
.macchiato-brand { display: inline-flex; align-items: center; color: inherit; }
.macchiato-word {
	font-size: 16.5px; font-weight: 600; letter-spacing: -0.025em; line-height: 1;
	text-transform: lowercase;
}
/* ── 精简工具调用行（默认仅显示 Purpose + 轻量工具名，点击展开完整详情） ── */
@keyframes mbot-tool-spin {
	to { transform: rotate(360deg); }
}
.mbot-tool-tree { border-radius: 6px; min-width: 0; }
.mbot-tool-subcalls {
	border-left: 0.5px solid var(--dsw-alias-border-l2, rgba(128,128,128,0.25));
	display: flex; flex-direction: column; gap: 3px;
	margin: 3px 0 2px 18px; padding-left: 8px;
}
.mbot-tool { display: flex; flex-direction: column; min-width: 0; }
.mbot-tool-row {
	appearance: none; border: 0; background: transparent;
	display: flex; align-items: center; gap: 8px;
	width: 100%; min-width: 0; min-height: 28px;
	padding: 4px 8px 4px 4px; border-radius: 7px;
	text-align: left; font: inherit; font-size: 13px; line-height: 19px;
	color: var(--dsw-alias-label-secondary, inherit);
	cursor: pointer; transition: background-color 0.12s ease, color 0.12s ease;
}
.mbot-tool-row:hover {
	background: var(--dsw-alias-interactive-bg-hover-solid, rgba(128,128,128,0.08));
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-tool-row:focus-visible {
	outline: none;
	box-shadow: inset 0 0 0 1.5px var(--mbot-logo-crema, #b46d34);
}
.mbot-tool-row[data-expandable="false"] { cursor: default; }
.mbot-tool-row[data-expandable="false"]:hover { background: transparent; }
.mbot-tool-icon {
	flex: none; width: 16px; height: 16px;
	display: grid; place-items: center;
	color: var(--dsw-alias-label-tertiary, currentColor);
}
.mbot-tool[data-state="running"] .mbot-tool-icon { color: var(--mbot-logo-crema, #b46d34); }
.mbot-tool[data-state="error"] .mbot-tool-icon { color: var(--dsw-alias-state-error-primary, #dc2626); }
.mbot-tool-spinner { animation: 0.9s linear infinite mbot-tool-spin; }
.mbot-tool-purpose {
	flex: 0 1 auto; min-width: 0;
	overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
	font-weight: 400;
}
.mbot-tool[data-state="running"] .mbot-tool-purpose { color: var(--dsw-alias-label-primary, inherit); }
.mbot-tool[data-state="error"] .mbot-tool-purpose { color: var(--dsw-alias-state-error-primary, #dc2626); }
.mbot-tool-name {
	flex: none; max-width: 180px;
	overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 11px; line-height: 16px; letter-spacing: -0.01em;
	padding: 1px 6px; border-radius: 5px;
	color: var(--dsw-alias-label-tertiary, #6b7280);
	background: var(--dsw-alias-markdown-code-block, rgba(128,128,128,0.08));
	border: 0.5px solid var(--dsw-alias-border-l1, rgba(128,128,128,0.16));
}
.mbot-tool-status {
	flex: none; font-size: 11px; line-height: 16px; font-weight: 500;
	padding: 1px 5px; border-radius: 4px;
}
.mbot-tool-status[data-kind="error"] {
	color: var(--dsw-alias-state-error-primary, #dc2626);
	background: rgba(220, 38, 38, 0.1);
}
.mbot-tool-status[data-kind="stopped"] {
	color: var(--dsw-alias-label-tertiary, #6b7280);
	background: rgba(128, 128, 128, 0.12);
}
.mbot-tool-chevron {
	flex: none; margin-left: auto;
	width: 14px; height: 14px; display: grid; place-items: center;
	color: var(--dsw-alias-label-caption, var(--dsw-alias-label-tertiary, currentColor));
	opacity: 0.55; transition: transform 0.14s ease, opacity 0.12s ease;
}
.mbot-tool-row:hover .mbot-tool-chevron,
.mbot-tool[data-open="true"] .mbot-tool-chevron { opacity: 0.95; }
.mbot-tool[data-open="true"] .mbot-tool-chevron { transform: rotate(90deg); }
.mbot-tool-panel {
	margin: 2px 0 6px 22px;
	border-radius: 9px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128,128,128,0.22));
	background: var(--dsw-alias-markdown-code-block, rgba(128,128,128,0.06));
	overflow: hidden; font-size: 12px;
}
.mbot-tool-panel-head {
	display: flex; align-items: center; flex-wrap: wrap; gap: 8px;
	padding: 7px 11px;
	border-bottom: 0.5px solid var(--dsw-alias-border-l1, rgba(128,128,128,0.16));
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-tool-wire {
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 11.5px; font-weight: 500;
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-tool-meta {
	font-size: 11px; color: var(--dsw-alias-label-tertiary, #6b7280);
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}
.mbot-tool-actions {
	margin-left: auto; display: inline-flex; align-items: center; gap: 6px;
}
.mbot-tool-action {
	appearance: none; border: 0.5px solid var(--dsw-alias-border-l3, rgba(128,128,128,0.28));
	background: transparent; color: var(--dsw-alias-label-secondary, inherit);
	font: inherit; font-size: 11px; line-height: 16px;
	padding: 2px 8px; border-radius: 6px; cursor: pointer;
	transition: background-color 0.12s ease, color 0.12s ease;
}
.mbot-tool-action:hover {
	background: var(--dsw-alias-interactive-bg-hover-solid, rgba(128,128,128,0.12));
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-tool-section {
	padding: 8px 11px;
}
.mbot-tool-section + .mbot-tool-section {
	border-top: 0.5px solid var(--dsw-alias-border-l1, rgba(128,128,128,0.14));
}
.mbot-tool-section-label {
	font-size: 10.5px; font-weight: 600; letter-spacing: 0.03em;
	color: var(--dsw-alias-label-tertiary, #6b7280);
	margin-bottom: 4px; display: flex; align-items: center; justify-content: space-between;
}
.mbot-tool-section-label[data-error="true"] {
	color: var(--dsw-alias-state-error-primary, #dc2626);
}
.mbot-tool-full-purpose {
	margin: 0; font-size: 12.5px; line-height: 1.5;
	color: var(--dsw-alias-label-primary, inherit);
	white-space: pre-wrap; word-break: break-word;
}
.mbot-tool-pre {
	margin: 0; max-height: 280px; overflow: auto;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 11.5px; line-height: 1.5;
	color: var(--dsw-alias-label-primary, inherit);
	white-space: pre-wrap; word-break: break-word;
	tab-size: 2;
}
.mbot-tool-pre[data-error="true"] {
	color: var(--dsw-alias-state-error-primary, #dc2626);
}
.mbot-tool-more {
	appearance: none; border: 0; background: transparent; padding: 4px 0 0;
	font: inherit; font-size: 11px; cursor: pointer;
	color: var(--mbot-logo-crema, #b46d34);
}
.mbot-tool-more:hover { text-decoration: underline; }
`;

		function ensureBrandStyles() {
			if (document.getElementById("lab-brand-css")) return;
			const style = document.createElement("style");
			style.id = "lab-brand-css";
			style.textContent = BRAND_CSS;
			document.head.appendChild(style);
		}

		/** Logo A（Layered Shot）：奶泡 / 焦糖油脂 / 浓缩三层几何切面，自动适配深浅主题。 */
		function MacchiatoMark(props) {
			const size = props && props.size ? props.size : 24;
			return jsxRuntime.jsxs("svg", {
				width: size,
				height: size,
				viewBox: "0 0 32 32",
				fill: "none",
				"aria-hidden": true,
				className: "macchiato-mark",
				children: [
					jsxRuntime.jsx("path", {
						d: "M6.8 7.8 C6.8 6.5 7.9 5.5 9.2 5.5 L22.8 5.5 C24.1 5.5 25.2 6.5 25.2 7.8 L24.85 11.1 C24.78 11.75 24.25 12.2 23.6 12.2 L8.4 12.2 C7.75 12.2 7.22 11.75 7.15 11.1 Z",
						fill: "var(--mbot-logo-foam)",
					}),
					jsxRuntime.jsx("path", {
						d: "M7.55 14.4 L24.45 14.4 L23.8 18.8 L8.2 18.8 Z",
						fill: "var(--mbot-logo-crema)",
					}),
					jsxRuntime.jsx("path", {
						d: "M8.6 21.0 L23.4 21.0 L22.7 24.2 C22.3 25.9 20.8 27.1 19.0 27.1 L13.0 27.1 C11.2 27.1 9.7 25.9 9.3 24.2 Z",
						fill: "var(--mbot-logo-espresso)",
					}),
				],
			});
		}

		function MacchiatoName() {
			return jsxRuntime.jsx("span", {
				className: "macchiato-brand",
				children: jsxRuntime.jsx("span", { className: "macchiato-word", children: "macchiato" }),
			});
		}

		/* Favicon（Logo A 深底三层切面，内嵌 data URI 免依赖静态资源） */
		const MACCHIATO_FAVICON =
			"data:image/svg+xml," +
			encodeURIComponent(
				'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">' +
					'<rect width="32" height="32" rx="7" fill="#121417"/>' +
					'<g transform="translate(3,3) scale(0.8125)">' +
					'<path d="M6.8 7.8 C6.8 6.5 7.9 5.5 9.2 5.5 L22.8 5.5 C24.1 5.5 25.2 6.5 25.2 7.8 L24.85 11.1 C24.78 11.75 24.25 12.2 23.6 12.2 L8.4 12.2 C7.75 12.2 7.22 11.75 7.15 11.1 Z" fill="#f4f4f5"/>' +
					'<path d="M7.55 14.4 L24.45 14.4 L23.8 18.8 L8.2 18.8 Z" fill="#d49762"/>' +
					'<path d="M8.6 21.0 L23.4 21.0 L22.7 24.2 C22.3 25.9 20.8 27.1 19.0 27.1 L13.0 27.1 C11.2 27.1 9.7 25.9 9.3 24.2 Z" fill="#525866"/>' +
					"</g></svg>",
			);

		function applyBrand(ctx) {
			ensureBrandStyles();
			const title = "macchiato";
			const previousTitle = document.title;

			/*
			 * 应用自己会在路由变化时重设 document.title / favicon，这里钉住：
			 * 用 MutationObserver 监听 <head>，一旦被改回去就立刻改回来（防抖到下一帧）。
			 */
			const pinHead = () => {
				if (document.title !== title) document.title = title;
				const icon = document.querySelector('link[rel~="icon"]');
				if (icon && icon.getAttribute("href") !== MACCHIATO_FAVICON) {
					icon.setAttribute("href", MACCHIATO_FAVICON);
				}
			};
			pinHead();
			let queued = false;
			const observer = new MutationObserver(() => {
				if (queued) return;
				queued = true;
				requestAnimationFrame(() => {
					queued = false;
					pinHead();
				});
			});
			observer.observe(document.head, { childList: true, subtree: true, characterData: true });
			observer.observe(document.documentElement, { childList: true, subtree: false });

			const link = document.querySelector('link[rel~="icon"]');
			const previousHref = link ? link.getAttribute("href") : null;
			if (link) link.setAttribute("href", MACCHIATO_FAVICON);

			const effect = ctx.effect(
				() =>
					ctx.slots.inject("sidebar.brand.mark", () =>
						ctx.slots.register({ name: "sidebar.brand.mark", key: "macchiato" }, MacchiatoMark),
					),
				"brand: sidebar mark",
			);
			ctx.effect(
				() =>
					ctx.slots.inject("sidebar.brand.name", () =>
						ctx.slots.register({ name: "sidebar.brand.name", key: "macchiato" }, MacchiatoName),
					),
				"brand: sidebar name",
			);
			ctx.effect(
				() =>
					ctx.slots.inject("conversation.hero.brand.mark", () =>
						ctx.slots.register({ name: "conversation.hero.brand.mark", key: "macchiato" }, () =>
							jsxRuntime.jsx(MacchiatoMark, { size: 34 }),
						),
					),
				"brand: hero mark",
			);
			return () => {
				observer.disconnect();
				document.title = previousTitle;
				if (link && previousHref !== null) link.setAttribute("href", previousHref);
				if (typeof effect === "function") effect();
			};
		}


		/** 将服务端返回的工作区信息归一为头部/侧栏 tag 展示模型。 */
		function deriveWorkspaceTagView(info) {
			if (!info || typeof info !== "object") return null;
			const mode = String(info.mode || "").trim();
			const login = String(info.login || "").trim();
			const root = String(info.root || "").trim();
			if (mode === "remote" && login) {
				const offline = info.online === false;
				const loc = root ? `${login}:${root}` : login;
				return {
					kind: "remote",
					label: login,
					offline,
					root,
					title: `远程工作区：${loc}${offline ? "（离线）" : ""}`,
				};
			}
			if (mode === "local") {
				return {
					kind: "local",
					label: "云端",
					offline: false,
					root,
					title: root ? `云端工作区：${root}` : "云端工作区",
				};
			}
			return null;
		}

		/**
		 * 只读反查侧栏 `sessionRow` DOM 对应的 `sessionId`：
		 * 优先沿 React fiber 读取 `SessionNodeItem` 的 `node.id`（重名、分组、拖拽、搜索均精确），
		 * 缺失时回退到无歧义的标题索引。
		 */
		function resolveSidebarRowSessionId(rowEl, titleIndex) {
			if (!rowEl || typeof rowEl !== "object") return "";
			try {
				const keys = Object.keys(rowEl);
				const fiberKey = keys.find(
					(k) => k.startsWith("__reactFiber$") || k.startsWith("__reactInternalInstance$"),
				);
				if (fiberKey) {
					let cur = rowEl[fiberKey];
					for (let hops = 0; hops < 14 && cur; hops += 1) {
						const props = cur.memoizedProps;
						const candidate = props?.node?.id ?? props?.result?.id;
						if (typeof candidate === "string" && candidate.startsWith("session-")) {
							return candidate;
						}
						cur = cur.return;
					}
				}
			} catch {
				/* ignore fiber inspection errors */
			}
			if (titleIndex && typeof titleIndex.get === "function") {
				const titleEl = rowEl.querySelector?.('[class*="_title"]');
				const raw = String(titleEl?.textContent || "").trim();
				if (raw) {
					const matched = titleIndex.get(raw);
					if (typeof matched === "string" && matched) return matched;
				}
			}
			return "";
		}

		function normalizeWorkspaceEntry(raw) {
			if (!raw || typeof raw !== "object") return null;
			const mode = String(raw.mode || "").trim();
			const login = String(raw.login || "").trim();
			const root = String(raw.root || "").trim();
			if (mode === "remote" && login) {
				const online = typeof raw.online === "boolean" ? raw.online : null;
				return { mode: "remote", login, root, online };
			}
			if (mode === "local") {
				return { mode: "local", login: "", root, online: true };
			}
			return null;
		}

		function workspaceEntryEqual(a, b) {
			if (a === b) return true;
			if (!a || !b) return false;
			return a.mode === b.mode && a.login === b.login && a.root === b.root && a.online === b.online;
		}

		/** 共享轻量工作区元数据 store（供侧栏远程胶囊、HoverCard 与顶部对话标题栏标签共用）。 */
		function createWorkspaceTagStore(ctx) {
			const bySession = new Map();
			const probedAt = new Map();
			const listeners = new Set();
			let inflightAll = null;
			let lastAllAt = 0;
			let disposed = false;
			const switchTimers = new Set();

			const emit = () => {
				for (const fn of Array.from(listeners)) {
					try {
						fn();
					} catch {
						/* ignore listener errors */
					}
				}
			};

			const merge = (sid, raw) => {
				const id = String(sid || "").trim();
				if (!id || disposed) return false;
				const next = normalizeWorkspaceEntry(raw);
				const prev = bySession.get(id) ?? null;
				if (!next) {
					if (raw && raw.mode === "none" && prev !== null) {
						bySession.delete(id);
						emit();
						return true;
					}
					return false;
				}
				const merged =
					next.mode === "remote" &&
					prev?.mode === "remote" &&
					prev.login === next.login
						? {
								mode: "remote",
								login: next.login,
								root: next.root || prev.root,
								online: next.online !== null ? next.online : prev.online,
							}
						: next.mode === "local" && prev?.mode === "local"
							? { mode: "local", login: "", root: next.root || prev.root, online: true }
							: next;
				if (workspaceEntryEqual(prev, merged)) return false;
				bySession.set(id, merged);
				emit();
				return true;
			};

			const refreshAll = async ({ force = false } = {}) => {
				if (disposed || typeof fetch !== "function") return;
				if (!force && Date.now() - lastAllAt < 2_500) return;
				if (inflightAll) return inflightAll;
				inflightAll = (async () => {
					try {
						const resp = await fetch("/mbot-auth/session-workspaces", {
							credentials: "same-origin",
							cache: "no-store",
						});
						if (!resp.ok || disposed) return;
						const data = await resp.json();
						const map = data?.sessions;
						if (!map || typeof map !== "object") return;
						lastAllAt = Date.now();
						let changed = false;
						const seen = new Set();
						for (const [sid, raw] of Object.entries(map)) {
							const id = String(sid || "").trim();
							if (!id) continue;
							seen.add(id);
							const next = normalizeWorkspaceEntry(raw);
							const prev = bySession.get(id) ?? null;
							if (!next) {
								if (prev !== null) {
									bySession.delete(id);
									changed = true;
								}
								continue;
							}
							const merged =
								next.mode === "remote" && prev?.mode === "remote" && prev.login === next.login
									? {
											mode: "remote",
											login: next.login,
											root: next.root || prev.root,
											online: next.online !== null ? next.online : prev.online,
										}
									: next.mode === "local" && prev?.mode === "local"
										? { mode: "local", login: "", root: next.root || prev.root, online: true }
										: next;
							if (!workspaceEntryEqual(prev, merged)) {
								bySession.set(id, merged);
								changed = true;
							}
						}
						for (const existingId of Array.from(bySession.keys())) {
							if (!seen.has(existingId)) {
								bySession.delete(existingId);
								changed = true;
							}
						}
						if (changed) emit();
					} catch {
						/* ignore transient network hiccup */
					} finally {
						inflightAll = null;
					}
				})();
				return inflightAll;
			};

			const refreshOne = async (sid, { force = false } = {}) => {
				const id = String(sid || "").trim();
				if (!id || disposed || typeof fetch !== "function") return;
				const last = probedAt.get(id) ?? 0;
				if (!force && Date.now() - last < 30_000) return;
				probedAt.set(id, Date.now());
				try {
					const qs = `sessionId=${encodeURIComponent(id)}${force ? "&refresh=1" : ""}`;
					const resp = await fetch(`/mbot-auth/workspace-root?${qs}`, {
						credentials: "same-origin",
						cache: "no-store",
					});
					if (!resp.ok || disposed) return;
					const data = await resp.json();
					merge(id, data);
				} catch {
					/* ignore transient network hiccup */
				}
			};

			const currentSessionId = () => {
				try {
					const cur = ctx.sessions?.list?.getSnapshot?.()?.current;
					if (typeof cur === "string" && cur.trim()) return cur.trim();
				} catch {
					/* ignore */
				}
				return "";
			};

			const scheduleAfterSwitch = () => {
				if (disposed) return;
				for (const delay of [400, 1_800]) {
					const timer = setTimeout(() => {
						switchTimers.delete(timer);
						if (disposed) return;
						void refreshAll({ force: true });
						const cur = currentSessionId();
						if (cur) void refreshOne(cur, { force: true });
					}, delay);
					switchTimers.add(timer);
				}
			};

			const onVisibility = () => {
				if (typeof document !== "undefined" && !document.hidden) {
					void refreshAll({ force: false });
				}
			};
			if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
				document.addEventListener("visibilitychange", onVisibility);
			}

			const poll = setInterval(() => {
				if (typeof document !== "undefined" && document.hidden) return;
				void refreshAll({ force: false });
			}, 6_000);

			void refreshAll({ force: true });

			return {
				get(sid) {
					return bySession.get(String(sid || "").trim()) ?? null;
				},
				merge,
				refreshAll,
				refreshOne,
				scheduleAfterSwitch,
				subscribe(fn) {
					if (typeof fn !== "function") return () => {};
					listeners.add(fn);
					return () => {
						listeners.delete(fn);
					};
				},
				dispose() {
					disposed = true;
					clearInterval(poll);
					for (const t of switchTimers) clearTimeout(t);
					switchTimers.clear();
					if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
						document.removeEventListener("visibilitychange", onVisibility);
					}
					listeners.clear();
				},
			};
		}

		/** 顶部对话标题栏 `conversation.session.header.actions` 工作区标签组件。 */
		function WorkspaceTagGlyph({ kind }) {
			if (kind === "remote") {
				return jsxRuntime.jsxs("svg", {
					width: 12,
					height: 12,
					viewBox: "0 0 16 16",
					fill: "none",
					"aria-hidden": true,
					children: [
						jsxRuntime.jsx("rect", {
							x: 2.25,
							y: 3.25,
							width: 11.5,
							height: 7.75,
							rx: 1.5,
							stroke: "currentColor",
							strokeWidth: 1.35,
						}),
						jsxRuntime.jsx("path", {
							d: "M1.25 12.75H14.75",
							stroke: "currentColor",
							strokeWidth: 1.35,
							strokeLinecap: "round",
						}),
					],
				});
			}
			return jsxRuntime.jsx("svg", {
				width: 12,
				height: 12,
				viewBox: "0 0 16 16",
				fill: "none",
				"aria-hidden": true,
				children: jsxRuntime.jsx("path", {
					d: "M4.6 12.25H11.6C13.06 12.25 14.25 11.09 14.25 9.65C14.25 8.32 13.23 7.22 11.93 7.07C11.53 5.18 9.86 3.75 7.85 3.75C5.67 3.75 3.88 5.42 3.7 7.56C2.58 7.86 1.75 8.87 1.75 10.08C1.75 11.28 2.72 12.25 3.92 12.25H4.6Z",
					stroke: "currentColor",
					strokeWidth: 1.3,
					strokeLinejoin: "round",
				}),
			});
		}

		/**
		 * 安装侧栏远程工作区胶囊（`data-mbot-ws` + CSS `::after`，零 React 文本节点改动）
		 * 以及顶部对话标题栏的工作区标签 slot。
		 */
		function installWorkspaceTags(ctx, wsStore) {
			function MbotWorkspaceHeaderTag({ sessionId }) {
				const sid = String(sessionId || "").trim();
				const [, setTick] = react.useState(0);
				useEffectSafe(() => {
					const unsub = wsStore.subscribe(() => setTick((n) => n + 1));
					if (sid) {
						void wsStore.refreshAll({ force: false });
						void wsStore.refreshOne(sid, { force: false });
					}
					return unsub;
				}, [sid]);
				if (!sid) return null;
				const view = deriveWorkspaceTagView(wsStore.get(sid));
				if (!view) return null;
				return jsxRuntime.jsxs("span", {
					className: "mbot-ws-header-tag",
					"data-kind": view.kind,
					"data-offline": view.offline ? "true" : undefined,
					title: view.title,
					"aria-label": view.title,
					children: [
						jsxRuntime.jsx(WorkspaceTagGlyph, { kind: view.kind }),
						jsxRuntime.jsx("span", {
							className: "mbot-ws-header-name",
							children: view.label,
						}),
						view.offline &&
							jsxRuntime.jsx("span", {
								className: "mbot-ws-header-state",
								children: "离线",
							}),
					],
				});
			}

			ctx.effect(
				() =>
					ctx.slots.inject("conversation.session.header.actions", () =>
						ctx.slots.register(
							{
								name: "conversation.session.header.actions",
								id: "mbot-workspace-tag",
								order: 5,
							},
							MbotWorkspaceHeaderTag,
						),
					),
				"lab-mbot: conversation header workspace tag",
			);

			ctx.effect(() => {
				if (typeof document === "undefined" || !document.body) return undefined;
				let disposed = false;
				let queued = false;
				let hoveredRowMeta = null;

				const buildTitleIndex = () => {
					const index = new Map();
					const ambiguous = new Set();
					try {
						const snap = ctx.sessions?.list?.getSnapshot?.();
						const byId = snap?.byId;
						if (!byId || typeof byId !== "object") return index;
						for (const s of Object.values(byId)) {
							if (!s || typeof s.id !== "string") continue;
							const t = String(s.displayTitle || s.title || "").trim();
							if (!t || ambiguous.has(t)) continue;
							const existingId = index.get(t);
							if (!existingId) {
								index.set(t, s.id);
							} else {
								const prevWs = wsStore.get(existingId);
								const nextWs = wsStore.get(s.id);
								const sameRemote =
									(prevWs?.mode === "remote" ? prevWs.login : "") ===
									(nextWs?.mode === "remote" ? nextWs.login : "");
								if (!sameRemote) {
									index.delete(t);
									ambiguous.add(t);
								}
							}
						}
					} catch {
						/* ignore */
					}
					return index;
				};

				const syncHoverCards = () => {
					const titles = document.querySelectorAll('[class*="_hoverTitle"]');
					for (const el of titles) {
						const text = String(el.textContent || "").trim();
						if (
							hoveredRowMeta &&
							hoveredRowMeta.login &&
							text &&
							text === hoveredRowMeta.title &&
							!text.endsWith(` @${hoveredRowMeta.login}`)
						) {
							if (el.getAttribute("data-mbot-ws") !== hoveredRowMeta.login) {
								el.setAttribute("data-mbot-ws", hoveredRowMeta.login);
							}
						} else if (el.hasAttribute("data-mbot-ws")) {
							el.removeAttribute("data-mbot-ws");
						}
					}
				};

				const syncRows = () => {
					if (disposed) return;
					const rows = document.querySelectorAll('[class*="_sessionRow"]');
					const titleIndex = rows.length > 0 ? buildTitleIndex() : null;
					for (const row of rows) {
						const sid = resolveSidebarRowSessionId(row, titleIndex);
						const info = sid ? wsStore.get(sid) : null;
						const titleText = String(row.querySelector?.('[class*="_title"]')?.textContent || "").trim();
						if (info?.mode === "remote" && info.login && !titleText.endsWith(` @${info.login}`)) {
							if (row.getAttribute("data-mbot-ws") !== info.login) {
								row.setAttribute("data-mbot-ws", info.login);
							}
							if (info.online === false) {
								if (row.getAttribute("data-mbot-ws-offline") !== "true") {
									row.setAttribute("data-mbot-ws-offline", "true");
								}
							} else if (row.hasAttribute("data-mbot-ws-offline")) {
								row.removeAttribute("data-mbot-ws-offline");
							}
						} else {
							if (row.hasAttribute("data-mbot-ws")) row.removeAttribute("data-mbot-ws");
							if (row.hasAttribute("data-mbot-ws-offline")) row.removeAttribute("data-mbot-ws-offline");
						}
					}
					syncHoverCards();
				};

				const schedule = () => {
					if (queued || disposed) return;
					queued = true;
					queueMicrotask(() => {
						queued = false;
						syncRows();
					});
				};

				const onPointerOver = (event) => {
					const row = event.target?.closest?.('[class*="_sessionRow"]');
					if (!row) return;
					const login = String(row.getAttribute("data-mbot-ws") || "").trim();
					const title = String(row.querySelector?.('[class*="_title"]')?.textContent || "").trim();
					hoveredRowMeta = login && title ? { login, title } : null;
					schedule();
				};

				const onPointerLeaveSidebar = (event) => {
					const row = event.target?.closest?.('[class*="_sessionRow"]');
					if (row && !row.contains(event.relatedTarget)) {
						/* 保留到下一条 hover 或 popover 关闭后再清理，避免移动到 HoverCard 时闪烁 */
						schedule();
					}
				};

				const observer =
					typeof MutationObserver === "function" ? new MutationObserver(schedule) : null;
				observer?.observe(document.body, { childList: true, subtree: true });
				document.addEventListener("pointerover", onPointerOver, true);
				document.addEventListener("pointerout", onPointerLeaveSidebar, true);
				const unsubWs = wsStore.subscribe(schedule);
				let unsubSessions = null;
				if (typeof ctx.sessions?.list?.subscribe === "function") {
					let lastSid = "";
					unsubSessions = ctx.sessions.list.subscribe(() => {
						schedule();
						try {
							const cur = String(ctx.sessions.list.getSnapshot?.()?.current || "").trim();
							if (cur && cur !== lastSid) {
								lastSid = cur;
								void wsStore.refreshAll({ force: false });
							}
						} catch {
							/* ignore */
						}
					});
				}
				syncRows();
				return () => {
					disposed = true;
					observer?.disconnect();
					document.removeEventListener("pointerover", onPointerOver, true);
					document.removeEventListener("pointerout", onPointerLeaveSidebar, true);
					unsubWs();
					if (typeof unsubSessions === "function") unsubSessions();
				};
			}, "lab-mbot: sidebar session workspace tags");
		}

		/**
		 * 将右侧「工作区文件」顶部路径栏显示替换为当前 Thread 真实工作区（如 `macbook:/Users/osc7`、
		 * `sii:/...` 或 `/home/m_principal_...`）。仅写 `data-mbot-root` 属性配合 CSS `::before`，
		 * 不改任何 React 托管的 DOM 文本节点。
		 */
		function installWorkspaceRootLabel(ctx, wsStore) {
			const HEADER_SEL = '[data-files-root] div[data-files-path]:not([data-files-entry])';
			const sessions = ctx.sessions;
			const cache = new Map();
			const lastShownBySession = new Map();
			let reqSeq = 0;
			let disposed = false;

			const currentSessionId = () => {
				try {
					const fromStore = sessions?.list?.getSnapshot?.()?.current;
					if (typeof fromStore === "string" && fromStore.trim()) return fromStore.trim();
				} catch {
					/* ignore */
				}
				const match = String(location.pathname || "").match(/\/(session-[a-zA-Z0-9-]+)/);
				return match ? match[1] : "";
			};

			const applyDisplay = (headerEl, display, sid, { allowAutoReload = false } = {}) => {
				if (!headerEl || !headerEl.isConnected) return;
				if (!display) {
					headerEl.removeAttribute("data-mbot-root");
					return;
				}
				const prevForSession = lastShownBySession.get(sid);
				lastShownBySession.set(sid, display);
				if (headerEl.getAttribute("data-mbot-root") !== display) {
					headerEl.setAttribute("data-mbot-root", display);
				}
				if (headerEl.getAttribute("title") !== display) {
					headerEl.setAttribute("title", display);
				}
				if (allowAutoReload && prevForSession && prevForSession !== display) {
					const rootEl = headerEl.closest("[data-files-root]");
					const reloadBtn = rootEl?.querySelector?.("[data-files-reload]");
					reloadBtn?.click?.();
				}
			};

			const sync = async ({ force = false, allowAutoReload = false } = {}) => {
				if (disposed) return;
				const headerEl = document.querySelector(HEADER_SEL);
				if (!headerEl) return;
				const sid = currentSessionId();
				if (!sid) return;
				const hit = cache.get(sid);
				if (!force && hit && Date.now() - hit.at < 5_000) {
					applyDisplay(headerEl, hit.display, sid, { allowAutoReload: false });
					return;
				}
				const seq = ++reqSeq;
				try {
					const qs = `sessionId=${encodeURIComponent(sid)}${force ? "&refresh=1" : ""}`;
					const resp = await fetch(`/mbot-auth/workspace-root?${qs}`, {
						credentials: "same-origin",
						cache: "no-store",
					});
					if (!resp.ok || disposed || seq !== reqSeq) return;
					const data = await resp.json();
					wsStore?.merge?.(sid, data);
					const display = typeof data?.display === "string" ? data.display.trim() : "";
					cache.set(sid, { at: Date.now(), display });
					const liveHeader = document.querySelector(HEADER_SEL);
					if (liveHeader && currentSessionId() === sid) {
						applyDisplay(liveHeader, display, sid, { allowAutoReload });
					}
				} catch {
					/* ignore transient network hiccup */
				}
			};

			let queued = false;
			const schedule = () => {
				if (queued || disposed) return;
				queued = true;
				queueMicrotask(() => {
					queued = false;
					if (document.querySelector(HEADER_SEL)) void sync();
				});
			};

			const observer = new MutationObserver(schedule);
			observer.observe(document.body, { childList: true, subtree: true });

			const onReloadClick = (event) => {
				const btn = event.target?.closest?.("[data-files-reload]");
				if (btn) {
					void sync({ force: true, allowAutoReload: false });
					void wsStore?.refreshAll?.({ force: true });
				}
			};
			document.addEventListener("click", onReloadClick, true);

			let unsubSessions = null;
			if (typeof sessions?.list?.subscribe === "function") {
				let lastSid = currentSessionId();
				unsubSessions = sessions.list.subscribe(() => {
					const nextSid = currentSessionId();
					if (nextSid !== lastSid) {
						lastSid = nextSid;
						void sync({ force: false, allowAutoReload: false });
					}
				});
			}

			const poll = setInterval(() => {
				if (document.querySelector(HEADER_SEL)) {
					void sync({ force: false, allowAutoReload: true });
				}
			}, 10_000);

			schedule();
			return () => {
				disposed = true;
				observer.disconnect();
				document.removeEventListener("click", onReloadClick, true);
				if (typeof unsubSessions === "function") unsubSessions();
				clearInterval(poll);
			};
		}

		/* ================================================================
		 * 对话行内路径点击预览（包装 DSH 原生 `chatFileMentions`）：
		 *   1. `ui-deliverables` 默认点行内 `deliverables/presented` 路径会 POST
		 *      `/api/present.open`（尝试宿主机桌面打开，无头 Linux 报 409），这里统一
		 *      改为 `owner.openFile(...)` 直接在右侧栏预览；
		 *   2. 补充追踪 mbot 工具名（`write_file`/`modify_file`/`attach_*`），让本轮
		 *      改动/交付文件的精确路径、相对后缀与唯一文件名都可点击且复用同一侧栏标签；
		 *   3. 对历史消息和跨渠道同步消息里的行内文件路径（含 `:line` / `#L123`）做严格
		 *      白名单识别，避免误伤 `/api/present.open`、`image/png`、`HTTP/1.1` 等代码片段。
		 * ================================================================ */

		const KNOWN_FILE_EXTENSIONS = new Set([
			/* 图片与音视频 */
			"svg", "png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "avif", "tif", "tiff", "heic",
			"mp4", "webm", "mov", "mkv", "avi", "m4v", "mp3", "wav", "ogg", "flac", "m4a", "aac",
			/* 文档与网页 */
			"pdf", "html", "htm", "xhtml", "css", "scss", "sass", "less",
			"md", "mdx", "markdown", "rst", "txt", "rtf", "tex", "latex", "bib", "org", "adoc",
			"doc", "docx", "xls", "xlsx", "ppt", "pptx", "epub",
			/* 数据、配置与日志 */
			"json", "jsonl", "ndjson", "jsonc", "json5", "yaml", "yml", "toml",
			"ini", "cfg", "conf", "env", "properties", "xml", "plist",
			"csv", "tsv", "sql", "log", "out", "err", "diff", "patch", "lock", "sum",
			"har", "graphql", "gql", "proto", "avsc",
			/* 代码与脚本 */
			"py", "pyi", "pyx", "ipynb", "js", "mjs", "cjs", "jsx", "ts", "mts", "cts", "tsx",
			"vue", "svelte", "astro", "go", "rs", "c", "h", "cc", "cpp", "cxx", "hh", "hpp", "hxx",
			"cu", "cuh", "cs", "java", "kt", "kts", "scala", "swift", "m", "mm",
			"rb", "php", "pl", "pm", "lua", "r", "rmd", "jl", "hs", "ml", "mli",
			"ex", "exs", "erl", "clj", "cljs", "dart", "zig", "nim", "v", "sol",
			"sh", "bash", "zsh", "fish", "ps1", "bat", "cmd", "awk", "sed",
			"mk", "cmake", "gradle", "tf", "tfvars", "hcl", "nix",
			"service", "socket", "timer", "target", "nginx", "pem", "crt", "pub",
			"wat", "asm", "s",
		]);

		const KNOWN_FILENAMES = new Set([
			"Makefile", "Dockerfile", "Containerfile", "Jenkinsfile", "Vagrantfile",
			"Procfile", "Gemfile", "Rakefile", "Brewfile",
			"README", "LICENSE", "CHANGELOG", "NOTICE",
			".gitignore", ".gitattributes", ".dockerignore", ".editorconfig",
			".env", ".env.local", ".env.example", ".bashrc", ".zshrc", ".vimrc",
		]);

		const HOSTNAME_TLD_RE =
			/^(?:localhost|\d{1,3}(?:\.\d{1,3}){3}|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|dev|ai|cn|edu|gov|co|app|me|tv|gg|xyz|uk|de|jp|fr|ru|local))(?::\d+)?$/i;
		const URI_SCHEME_RE = /^[A-Za-z][A-Za-z0-9+.-]*:/;
		const UNSAFE_PATH_CHARS_RE = /[\s\x00-\x1f\x7f*?<>|"'`;$()[\]{}]/;
		const LINE_HASH_RE = /#L(\d+)(?:-L?\d+)?$/;
		const LINE_COLON_RE = /:(\d+)(?::\d+)?$/;

		function mentionBasename(filePath) {
			const at = Math.max(filePath.lastIndexOf("/"), filePath.lastIndexOf("\\"));
			return at === -1 ? filePath : filePath.slice(at + 1);
		}

		function stripDotSlash(filePath) {
			return filePath.replace(/\\/g, "/").replace(/^(?:\.\/)+/, "");
		}

		function splitLineSuffix(raw) {
			const hash = raw.match(LINE_HASH_RE);
			if (hash) {
				const line = Number(hash[1]);
				if (Number.isSafeInteger(line) && line >= 1 && line <= 10_000_000) {
					return { path: raw.slice(0, raw.length - hash[0].length), line };
				}
			}
			const colon = raw.match(LINE_COLON_RE);
			if (colon) {
				const line = Number(colon[1]);
				if (Number.isSafeInteger(line) && line >= 1 && line <= 10_000_000) {
					return { path: raw.slice(0, raw.length - colon[0].length), line };
				}
			}
			return { path: raw, line: undefined };
		}

		function parseInlineFileMention(rawValue) {
			if (typeof rawValue !== "string") return null;
			const trimmed = rawValue.trim();
			if (!trimmed || trimmed.length > 512) return null;
			const { path: candidateRaw, line } = splitLineSuffix(trimmed);
			const candidate = candidateRaw.trim();
			if (!candidate || !candidate.includes("/")) return null;
			if (UNSAFE_PATH_CHARS_RE.test(candidate)) return null;
			if (
				candidate.startsWith("//") ||
				candidate.startsWith("-") ||
				candidate.startsWith("@") ||
				candidate.startsWith("~") ||
				URI_SCHEME_RE.test(candidate)
			) {
				return null;
			}
			const normalized = candidate.replace(/\\/g, "/");
			if (normalized.endsWith("/")) return null;
			const segments = normalized.split("/");
			if (segments.some((seg) => seg === "..")) return null;
			if (!normalized.startsWith("/")) {
				const first = segments[0];
				if (first && first !== "." && HOSTNAME_TLD_RE.test(first)) return null;
			}
			const base = segments[segments.length - 1];
			if (!base || base === "." || base === "..") return null;
			if (!KNOWN_FILENAMES.has(base)) {
				const dot = base.lastIndexOf(".");
				if (dot <= 0 || dot === base.length - 1) return null;
				const ext = base.slice(dot + 1).toLowerCase();
				if (!KNOWN_FILE_EXTENSIONS.has(ext)) return null;
			}
			const openPath = normalized.startsWith("/") ? normalized : stripDotSlash(normalized);
			if (!openPath) return null;
			return { path: openPath, line };
		}

		function extractMbotToolPaths(name, rawArgs) {
			let args = rawArgs;
			if (typeof args === "string") {
				if (!args.trim()) return [];
				try {
					args = JSON.parse(args);
				} catch {
					return [];
				}
			}
			if (!args || typeof args !== "object" || Array.isArray(args)) return [];
			const out = [];
			const add = (value) => {
				if (typeof value !== "string") return;
				const trimmed = value.trim();
				if (!trimmed || /^https?:\/\//i.test(trimmed)) return;
				out.push(trimmed);
			};
			switch (name) {
				case "write_file":
				case "modify_file":
				case "edit_file":
				case "create_file":
				case "patch_file":
					add(args.path ?? args.file_path);
					break;
				case "attach_image_to_reply":
					add(args.image_path);
					break;
				case "attach_file_to_reply":
					add(args.file_path);
					break;
				case "attach_media":
					add(args.path);
					if (Array.isArray(args.paths)) {
						for (const item of args.paths) add(item);
					}
					break;
				default:
					break;
			}
			return out;
		}

		const mbotFilesDefinition = {
			kind: "mbot-files",
			match: (event) => {
				if (event?.type === "turn/start" && event.data?.turn !== undefined) {
					return { id: String(event.data.turn), role: "start" };
				}
				if (event?.type === "tool/call" && event.data?.turn !== undefined) {
					return { id: String(event.data.turn), role: "update" };
				}
				if (event?.type === "tool/result" && event.surfaceOp === "append" && event.data?.turn !== undefined) {
					return { id: String(event.data.turn), role: "update" };
				}
				return null;
			},
			start: (_context, match) => ({
				turn: match.event.data.turn,
				calls: new Map(),
				paths: [],
			}),
			update: (context, match) => {
				const event = match.event;
				if (event.type === "tool/call") {
					const found = extractMbotToolPaths(event.data?.name, event.data?.arguments);
					if (found.length === 0) return context.state;
					const calls = new Map(context.state.calls);
					calls.set(String(event.data.callId), found);
					return { ...context.state, calls };
				}
				if (event.type !== "tool/result") return context.state;
				const firstBlock = event.data?.message?.content?.[0];
				if (firstBlock?.isError === true) return context.state;
				const callId = String(event.data?.message?.source?.callId ?? "");
				const found = context.state.calls.get(callId);
				if (!found || found.length === 0) return context.state;
				const next = [...context.state.paths];
				for (const path of found) next.push({ seq: event.seq, path });
				return { ...context.state, paths: next };
			},
			buildLocationData: (context, scope, previous) => {
				if (scope !== "turn" || context.state === undefined) return null;
				if (
					previous?.kind === "turn" &&
					previous.turn === context.state.turn &&
					previous.key === "mbot-files" &&
					previous.value?.paths === context.state.paths
				) {
					return previous;
				}
				return {
					kind: "turn",
					turn: context.state.turn,
					key: "mbot-files",
					value: { paths: context.state.paths },
				};
			},
		};

		function collectTurnKnownPaths(owner) {
			const dataMap = owner?.turn?.data;
			const ownerSeq = typeof owner?.seq === "number" ? owner.seq : Number.POSITIVE_INFINITY;
			if (!dataMap || typeof dataMap.get !== "function") return [];
			const seen = new Set();
			const paths = [];
			const push = (value) => {
				if (typeof value !== "string") return;
				const trimmed = value.trim();
				if (!trimmed || seen.has(trimmed)) return;
				seen.add(trimmed);
				paths.push(trimmed);
			};
			const deliv = dataMap.get("deliverables");
			for (const file of deliv?.presented ?? []) {
				if (typeof file?.seq === "number" && file.seq < ownerSeq) push(file.path);
			}
			for (const item of deliv?.produced ?? []) {
				if (typeof item?.seq === "number" && item.seq <= ownerSeq) push(item.path);
			}
			const mbot = dataMap.get("mbot-files");
			for (const item of mbot?.paths ?? []) {
				if (typeof item?.seq === "number" && item.seq <= ownerSeq) push(item.path);
			}
			/* 若同时记录了绝对路径（如 presented）与指向同一文件的相对路径（如 write_file），保留绝对路径以复用同一侧栏标签并保持 basename 唯一。 */
			const absolutes = paths.filter((p) => p.replace(/\\/g, "/").startsWith("/")).map((p) => p.replace(/\\/g, "/"));
			return paths.filter((p) => {
				const norm = p.replace(/\\/g, "/");
				if (norm.startsWith("/")) return true;
				const rel = stripDotSlash(norm);
				if (!rel) return false;
				const suffix = `/${rel}`;
				return absolutes.filter((abs) => abs.endsWith(suffix)).length !== 1;
			});
		}

		function matchKnownPath(knownPaths, rawCandidate) {
			if (!rawCandidate || knownPaths.length === 0) return undefined;
			if (knownPaths.includes(rawCandidate)) return rawCandidate;
			const clean = stripDotSlash(rawCandidate);
			if (!clean) return undefined;
			const exactNorm = knownPaths.filter((item) => stripDotSlash(item) === clean);
			if (exactNorm.length === 1) return exactNorm[0];
			if (clean.includes("/") && !clean.startsWith("/")) {
				const suffix = `/${clean}`;
				const bySuffix = knownPaths.filter((item) => item.replace(/\\/g, "/").endsWith(suffix));
				if (bySuffix.length === 1) return bySuffix[0];
			} else if (!clean.includes("/")) {
				const byBase = knownPaths.filter((item) => mentionBasename(item) === clean);
				if (byBase.length === 1) return byBase[0];
			}
			return undefined;
		}

		function buildChatFileMentions(owner) {
			if (!owner || typeof owner.openFile !== "function") return undefined;
			const knownPaths = collectTurnKnownPaths(owner);
			return {
				resolve(value) {
					if (typeof value !== "string") return undefined;
					const trimmed = value.trim();
					if (!trimmed) return undefined;

					let targetPath = matchKnownPath(knownPaths, trimmed);
					let line;
					if (targetPath === undefined) {
						const split = splitLineSuffix(trimmed);
						if (split.line !== undefined) {
							const matched = matchKnownPath(knownPaths, split.path.trim());
							if (matched !== undefined) {
								targetPath = matched;
								line = split.line;
							}
						}
					}
					if (targetPath === undefined) {
						const parsed = parseInlineFileMention(trimmed);
						if (!parsed) return undefined;
						targetPath = parsed.path;
						line = parsed.line;
					}
					const displayTitle = line !== undefined ? `${targetPath}:${line}` : targetPath;
					return {
						open: () => {
							if (line !== undefined) owner.openFile(targetPath, { line });
							else owner.openFile(targetPath);
						},
						label: `在侧边栏预览 ${displayTitle}`,
						title: displayTitle,
					};
				},
			};
		}

		function installChatFileMentions(ctx) {
			ctx.inject(["uiConversation"], (inner) => {
				try {
					const uc = inner.get("uiConversation");
					const dispose = uc?.events?.register?.(mbotFilesDefinition);
					if (typeof dispose === "function") inner.on("dispose", dispose);
				} catch {
					/* ignore if already registered or unavailable */
				}
			});
			ctx.inject(["chatFileMentions"], (inner) => {
				try {
					const service = inner.get("chatFileMentions");
					if (!service || typeof service.forClosing !== "function" || service.__mbotWrapped) return;
					const origForClosing = service.forClosing;
					service.__mbotWrapped = true;
					service.forClosing = (owner) => buildChatFileMentions(owner);
					inner.on("dispose", () => {
						service.forClosing = origForClosing;
						delete service.__mbotWrapped;
					});
				} catch {
					/* ignore */
				}
			});
		}

		/**
		 * 挑选最近活跃的真实会话（排除 subagent、已归档、blank 以及冷加载误判为 `blank:false` 的 0 轮无标题草稿）。
		 */
		function pickMostRecentRealSession(sessionsSnap, workspacesSnap) {
			if (!sessionsSnap || !Array.isArray(sessionsSnap.ids) || !sessionsSnap.byId) return null;
			const archived = new Set(Array.isArray(workspacesSnap?.archivedSessionIds) ? workspacesSnap.archivedSessionIds : []);
			let best = null;
			let bestUpdatedAt = Number.NEGATIVE_INFINITY;
			for (const id of sessionsSnap.ids) {
				const s = sessionsSnap.byId[id];
				if (!s || s.origin === "subagent" || archived.has(s.id) || s.blank === true) continue;
				const hasTitle = typeof s.title === "string" && s.title.trim().length > 0;
				const proj = s.projectionValues;
				const projBlank = proj?.sessionListMetadata?.blank === true;
				const projZeroTurns = proj?.sessionStats?.turns === 0;
				if (!hasTitle && (projBlank || projZeroTurns)) continue;
				const ts = Number.isFinite(Number(s.updatedAt)) ? Number(s.updatedAt) : Number.NEGATIVE_INFINITY;
				if (best === null || ts > bestUpdatedAt || (ts === bestUpdatedAt && s.id < best)) {
					best = s.id;
					bestUpdatedAt = ts;
				}
			}
			return best;
		}

		/**
		 * 方案 A：打开首页且未指定会话时，直接打开最近活跃的真实会话，
		 * 不再由 `UiWorkspaceService.watchNavigation()` 自动创建空白 `ubuntu` 草稿；
		 * 只有用户显式点击「新会话」（经 `openWorkspace`）或完全没有历史会话时才新建草稿。
		 */
		function installDefaultSessionNavigation(ctx) {
			ctx.inject(["uiWorkspace"], (inner) => {
				try {
					const uiWorkspace = inner.get("uiWorkspace");
					if (
						!uiWorkspace ||
						typeof uiWorkspace.connectWorkspace !== "function" ||
						typeof uiWorkspace.openWorkspace !== "function" ||
						uiWorkspace.__mbotDefaultNavWrapped
					) {
						return;
					}
					const origOpenWorkspace = uiWorkspace.openWorkspace;
					const origConnectWorkspace = uiWorkspace.connectWorkspace;
					let explicitDepth = 0;
					uiWorkspace.__mbotDefaultNavWrapped = true;
					uiWorkspace.openWorkspace = async function (...args) {
						explicitDepth += 1;
						try {
							return await origOpenWorkspace.apply(this, args);
						} finally {
							explicitDepth -= 1;
						}
					};
					uiWorkspace.connectWorkspace = async function (workspaceId) {
						if (explicitDepth === 0) {
							const sessionsSnap = this?.sessions?.list?.getSnapshot?.() ?? ctx.sessions?.list?.getSnapshot?.();
							const workspacesSnap = this?.workspaces?.list?.getSnapshot?.();
							const recentId = pickMostRecentRealSession(sessionsSnap, workspacesSnap);
							if (recentId) return recentId;
						}
						return origConnectWorkspace.call(this, workspaceId);
					};
					inner.on("dispose", () => {
						uiWorkspace.openWorkspace = origOpenWorkspace;
						uiWorkspace.connectWorkspace = origConnectWorkspace;
						delete uiWorkspace.__mbotDefaultNavWrapped;
					});
				} catch {
					/* ignore */
				}
			});
		}

		/**
		 * 通过官方 `ctx.locale` 安全覆写 DeepSeek 残留文案与中圆点 `·` 分隔符，
		 * 兼容插件先后加载顺序并在卸载时恢复原值。
		 */
		const LOCALE_OVERRIDES = {
			chat: {
				zh: {
					"chat.deepDiving": "思考中…",
					"message.turnProcess.separator": " / ",
					"message.retry.status": "{label}（{retry}/{maximum}），{seconds}s",
					"message.referenceSummary": "引用会话：{labels}",
					"message.context.recall.counts": "保留 {retained} 条，省略 {omitted} 条",
				},
				en: {
					"chat.deepDiving": "Thinking...",
					"message.turnProcess.separator": " / ",
					"message.retry.status": "{label} ({retry}/{maximum}), {seconds}s",
					"message.referenceSummary": "Referenced: {labels}",
					"message.context.recall.counts": "{retained} kept, {omitted} omitted",
				},
			},
			conversation: {
				zh: {
					"hero.headline": "macchiato",
					"hero.preview": "",
				},
				en: {
					"hero.headline": "macchiato",
					"hero.preview": "",
				},
			},
			trajectory: {
				zh: {
					"source.pluginNamed": "插件：{plugin}",
					"source.goalRound": "目标 / Round {round}",
					"request.labelCompaction": "请求 #{request}（压缩）",
					"request.compaction": "压缩 / {section}",
					"timeline.ttftDecoding": "首 token {ttft} / 解码 {decoding}",
				},
				en: {
					"source.pluginNamed": "Plugin: {plugin}",
					"source.goalRound": "Goal / Round {round}",
					"request.labelCompaction": "Request #{request} (Compaction)",
					"request.compaction": "Compaction / {section}",
					"timeline.ttftDecoding": "TTFT {ttft} / Decoding {decoding}",
				},
			},
		};

		function installLocaleOverrides(ctx) {
			ctx.inject(["locale"], (inner) => {
				try {
					const locale = inner.get("locale");
					if (!locale || typeof locale.dicts?.entries !== "function" || locale.__mbotLocalePatched) return;
					const saved = [];
					const patchDict = (ns, langKey, dict) => {
						const nsPatch = LOCALE_OVERRIDES[ns];
						if (!nsPatch || !dict || typeof dict !== "object") return false;
						const norm = String(langKey || "").toLowerCase();
						const patch = norm.startsWith("zh") ? nsPatch.zh : norm.startsWith("en") ? nsPatch.en : null;
						if (!patch) return false;
						let touched = false;
						for (const [k, v] of Object.entries(patch)) {
							if (Object.prototype.hasOwnProperty.call(dict, k) && dict[k] !== v) {
								if (!Object.isFrozen(dict)) {
									saved.push({ dict, key: k, prev: dict[k] });
									dict[k] = v;
									touched = true;
								}
							}
						}
						return touched;
					};
					let changed = false;
					for (const [ns, langMap] of locale.dicts.entries()) {
						if (typeof langMap?.entries !== "function") continue;
						for (const [langKey, dict] of langMap.entries()) {
							if (patchDict(ns, langKey, dict)) changed = true;
						}
					}
					if (changed && typeof locale.publish === "function" && locale.snapshot?.active) {
						locale.publish(locale.snapshot.active, false);
					}
					const origRegister = typeof locale.register === "function" ? locale.register : null;
					locale.__mbotLocalePatched = true;
					if (origRegister) {
						locale.register = function (ns, localeOrDicts, dict) {
							const disposer = origRegister.call(this, ns, localeOrDicts, dict);
							const langMap = this.dicts?.get?.(ns);
							if (typeof langMap?.entries === "function") {
								let patchedNow = false;
								for (const [langKey, entries] of langMap.entries()) {
									if (patchDict(ns, langKey, entries)) patchedNow = true;
								}
								if (patchedNow && typeof this.publish === "function" && this.snapshot?.active) {
									this.publish(this.snapshot.active, false);
								}
							}
							return disposer;
						};
					}
					inner.effect(() => () => {
						if (origRegister) locale.register = origRegister;
						for (let i = saved.length - 1; i >= 0; i -= 1) {
							const { dict, key, prev } = saved[i];
							dict[key] = prev;
						}
						delete locale.__mbotLocalePatched;
						if (saved.length > 0 && typeof locale.publish === "function" && locale.snapshot?.active) {
							locale.publish(locale.snapshot.active, false);
						}
					}, "lab-mbot: restore locale overrides");
				} catch {
					/* ignore */
				}
			});
		}

		/** 隐藏对话流里由底部权限下拉框产生的 `permission · preset ...` 噪音条（「轨迹」页仍保留审计）。 */
		function installCommandViewCleanup(ctx) {
			ctx.effect(
				() =>
					ctx.slots.inject("conversation.chat.commandview", () =>
						ctx.slots.register({ name: "conversation.chat.commandview", key: "permission" }, () => null),
					),
				"lab-mbot: hide permission command row in chat",
			);
		}

		/* ================================================================
		 * 精简工具调用卡片（接管 `conversation.chat.node` key="tool-call"）：
		 *   - 折叠态：单行显示 `purpose`（支持流式半截 JSON 提取；缺省时回退到最精简参数摘要）
		 *     + 右侧轻量等宽工具名徽章（`call_tool` 自动解包内层工具名，`mcp__srv__fn` 缩略为 `srv/fn`）；
		 *   - 展开态：点击整行展开完整 `purpose`、可读参数（`bash` 展示原始命令、`write_file`/`modify_file`
		 *     展开正文）与格式化输出（大文本自动截断并支持展开全部），文件工具附带「在侧边栏打开」按钮；
		 *   - 保留 `tool.call.toolview` 子槽以兼容 `ui-deliverables` (`present`) / `ui-skill` (`skill`)。
		 * ================================================================ */

		const TOOL_TEXT_PREVIEW_LIMIT = 8000;

		function safeParseJsonObject(raw) {
			if (raw && typeof raw === "object" && !Array.isArray(raw)) return raw;
			if (typeof raw !== "string" || !raw.trim()) return null;
			try {
				const parsed = JSON.parse(raw);
				return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
			} catch {
				return null;
			}
		}

		function extractStreamingJsonString(raw, key) {
			if (typeof raw !== "string" || !raw) return "";
			const re = new RegExp(`"${key}"\\s*:\\s*"((?:\\\\.|[^"\\\\])*)`);
			const match = raw.match(re);
			if (!match) return "";
			const body = match[1];
			try {
				return JSON.parse(`"${body}"`);
			} catch {
				return body.replace(/\\n/g, " ").replace(/\\t/g, " ").replace(/\\"/g, '"').replace(/\\\\/g, "\\");
			}
		}

		function collapseOneLine(text) {
			return String(text ?? "").replace(/\s+/g, " ").trim();
		}

		function shortenToolLabel(rawName) {
			const name = String(rawName ?? "").trim();
			if (!name) return "";
			if (name.startsWith("mcp__")) {
				const rest = name.slice(5);
				const sep = rest.indexOf("__");
				if (sep > 0 && sep < rest.length - 2) {
					return `${rest.slice(0, sep)}/${rest.slice(sep + 2)}`;
				}
				return rest;
			}
			return name;
		}

		function flattenToolResultContent(block) {
			if (!block || typeof block !== "object") return "";
			const parts = [];
			const visit = (list) => {
				if (!Array.isArray(list)) return;
				for (const item of list) {
					if (!item || typeof item !== "object") continue;
					if (item.type === "text" && typeof item.text === "string") {
						parts.push(item.text);
					} else if (item.type === "tool-result" && Array.isArray(item.content)) {
						visit(item.content);
					} else if (typeof item.text === "string") {
						parts.push(item.text);
					} else {
						try {
							parts.push(JSON.stringify(item, null, 2));
						} catch {
							parts.push(String(item));
						}
					}
				}
			};
			visit(block.content);
			if (parts.length === 0 && block.error && typeof block.error === "object") {
				const errLine = [block.error.name, block.error.code, block.error.message].filter(Boolean).join(": ");
				if (errLine) parts.push(errLine);
			}
			return parts.join("\n").trim();
		}

		function pickFallbackSummary(toolName, args, rawArgs) {
			if (args) {
				const directKeys = [
					"description",
					"summary",
					"query",
					"path",
					"file_path",
					"image_path",
					"url",
					"image_url",
					"file_url",
					"command",
					"target",
					"skill_name",
					"name",
					"title",
					"task",
					"content",
				];
				for (const key of directKeys) {
					const val = args[key];
					if (typeof val === "string" && val.trim()) {
						return collapseOneLine(val);
					}
				}
				if (Array.isArray(args.paths) && args.paths.length > 0) {
					const first = String(args.paths[0] ?? "").trim();
					if (first) return args.paths.length > 1 ? `${first} (+${args.paths.length - 1})` : first;
				}
			}
			for (const key of ["description", "query", "path", "command", "target", "url"]) {
				const partial = collapseOneLine(extractStreamingJsonString(rawArgs, key));
				if (partial) return partial;
			}
			return toolName || "工具调用";
		}

		function classifyToolIconKind(toolName) {
			const n = String(toolName || "").toLowerCase();
			if (n === "bash" || n === "pwsh" || n === "run_code" || n.endsWith("_exec")) return "terminal";
			if (n === "read_file" || n === "read" || n === "read_image" || n === "load_skill") return "read";
			if (n === "write_file" || n === "modify_file" || n === "edit_file" || n === "write" || n === "edit" || n === "memory_store" || n === "memory_update") return "edit";
			if (n === "web_search" || n === "extract_web_content" || n === "web_fetch") return "web";
			if (n.includes("search") || n === "grep" || n === "glob") return "search";
			if (n === "switch_workspace") return "switch";
			if (n.startsWith("attach_")) return "attach";
			return "generic";
		}

		function deriveMbotToolModel(wireToolName, block) {
			const done = Boolean(block && typeof block === "object" && "kind" in block);
			const rawName = String(wireToolName || (done ? block.call?.name : block?.name) || "").trim();
			const argsRaw = String((done ? block.call?.argsRaw : block?.argsRaw) ?? "");
			const state = !done
				? "running"
				: block.error?.code === "interrupted"
					? "stopped"
					: block.isError === true
						? "error"
						: "ok";

			const parsed = safeParseJsonObject(argsRaw);
			let effectiveName = rawName;
			let effectiveArgs = parsed;
			let wrappedViaCallTool = false;

			if (rawName === "call_tool" && parsed && typeof parsed.name === "string" && parsed.name.trim()) {
				effectiveName = parsed.name.trim();
				wrappedViaCallTool = true;
				const inner = safeParseJsonObject(parsed.arguments);
				if (inner) effectiveArgs = inner;
			} else if (rawName === "call_tool" && !parsed) {
				const streamedInner = extractStreamingJsonString(argsRaw, "name").trim();
				if (streamedInner) {
					effectiveName = streamedInner;
					wrappedViaCallTool = true;
				}
			}

			let purpose = "";
			if (parsed && typeof parsed.purpose === "string" && parsed.purpose.trim()) {
				purpose = parsed.purpose.trim();
			} else if (effectiveArgs && typeof effectiveArgs.purpose === "string" && effectiveArgs.purpose.trim()) {
				purpose = effectiveArgs.purpose.trim();
			} else if (!parsed && argsRaw) {
				purpose = extractStreamingJsonString(argsRaw, "purpose").trim();
			}

			const displayTool = shortenToolLabel(effectiveName);
			const outputRaw = done ? flattenToolResultContent(block) : "";
			const headline =
				collapseOneLine(purpose) ||
				(state === "error" && outputRaw ? collapseOneLine(outputRaw.split("\n")[0]) : "") ||
				pickFallbackSummary(displayTool || rawName, effectiveArgs, argsRaw);

			/* 可直接在右侧栏打开的工作区文件路径 */
			let openablePath = "";
			const fileArgSource = effectiveArgs || parsed;
			if (fileArgSource) {
				const pathTools = new Set([
					"read_file", "read", "read_image", "write_file", "write",
					"modify_file", "edit_file", "edit",
					"attach_file_to_reply", "attach_image_to_reply", "attach_media",
				]);
				if (pathTools.has(effectiveName)) {
					const cand =
						fileArgSource.path ??
						fileArgSource.file_path ??
						fileArgSource.image_path ??
						(Array.isArray(fileArgSource.paths) && fileArgSource.paths.length === 1 ? fileArgSource.paths[0] : "");
					if (typeof cand === "string" && cand.trim() && !/^https?:\/\//i.test(cand.trim())) {
						openablePath = cand.trim();
					}
				}
			}

			const metaParts = [];
			if (effectiveName === "bash" && effectiveArgs?.timeout !== undefined) {
				metaParts.push(`timeout ${effectiveArgs.timeout}s`);
			}
			if (effectiveName === "modify_file" && typeof effectiveArgs?.mode === "string" && effectiveArgs.mode) {
				metaParts.push(`mode ${effectiveArgs.mode}`);
			}
			if (effectiveName === "switch_workspace" && typeof effectiveArgs?.target === "string" && effectiveArgs.target) {
				metaParts.push(effectiveArgs.target);
			}

			const showBadge = Boolean(displayTool) && headline !== displayTool && headline !== rawName;
			const expandable = Boolean(argsRaw.trim() || outputRaw || (purpose && purpose.length > 48));

			return {
				done,
				state,
				rawName,
				effectiveName,
				displayTool,
				wrappedViaCallTool,
				purpose,
				headline,
				showBadge,
				iconKind: classifyToolIconKind(effectiveName),
				argsRaw,
				parsedArgs: effectiveArgs,
				openablePath,
				meta: metaParts.join(" / "),
				outputRaw,
				expandable,
			};
		}

		function buildExpandedSections(model) {
			const sections = [];
			if (model.purpose) {
				sections.push({ kind: "purpose", label: "目的", text: model.purpose });
			}
			const args = model.parsedArgs;
			if (args && typeof args === "object") {
				if (model.effectiveName === "bash" && typeof args.command === "string" && args.command.trim()) {
					sections.push({ kind: "code", label: "命令", text: args.command });
					const extra = {};
					for (const [k, v] of Object.entries(args)) {
						if (k === "purpose" || k === "command" || k === "timeout" || v === undefined) continue;
						extra[k] = v;
					}
					if (Object.keys(extra).length > 0) {
						sections.push({ kind: "code", label: "其他参数", text: JSON.stringify(extra, null, 2) });
					}
				} else if (
					(model.effectiveName === "write_file" || model.effectiveName === "modify_file") &&
					(typeof args.content === "string" || typeof args.old_text === "string" || typeof args.new_text === "string")
				) {
					const headerObj = {};
					for (const [k, v] of Object.entries(args)) {
						if (k === "purpose" || k === "content" || k === "old_text" || k === "new_text" || v === undefined) continue;
						headerObj[k] = v;
					}
					if (Object.keys(headerObj).length > 0) {
						sections.push({ kind: "code", label: "参数", text: JSON.stringify(headerObj, null, 2) });
					}
					if (typeof args.old_text === "string") {
						sections.push({ kind: "code", label: "替换前", text: args.old_text });
					}
					if (typeof args.new_text === "string") {
						sections.push({ kind: "code", label: "替换后", text: args.new_text });
					}
					if (typeof args.content === "string") {
						sections.push({ kind: "code", label: "写入内容", text: args.content });
					}
				} else {
					const rest = {};
					for (const [k, v] of Object.entries(args)) {
						if (k === "purpose" || v === undefined) continue;
						rest[k] = v;
					}
					if (Object.keys(rest).length > 0) {
						sections.push({ kind: "code", label: "参数", text: JSON.stringify(rest, null, 2) });
					}
				}
			} else if (model.argsRaw.trim()) {
				sections.push({ kind: "code", label: "参数", text: model.argsRaw });
			}

			if (model.done && model.outputRaw) {
				const isErr = model.state === "error";
				const parsedOut = safeParseJsonObject(model.outputRaw);
				if (parsedOut && model.effectiveName === "read_file" && typeof parsedOut.content === "string") {
					sections.push({ kind: "code", label: isErr ? "错误" : "文件内容", text: parsedOut.content, isError: isErr });
				} else if (parsedOut && (typeof parsedOut.stdout === "string" || typeof parsedOut.stderr === "string")) {
					const chunks = [];
					if (parsedOut.stdout) chunks.push(parsedOut.stdout);
					if (parsedOut.stderr) chunks.push(`[stderr]\n${parsedOut.stderr}`);
					const code = parsedOut.exit_code ?? parsedOut.returncode;
					const lbl = isErr ? "错误" : code && Number(code) !== 0 ? `输出 (exit ${code})` : "输出";
					sections.push({ kind: "code", label: lbl, text: chunks.join("\n\n") || "(无输出)", isError: isErr });
				} else if (parsedOut) {
					sections.push({
						kind: "code",
						label: isErr ? "错误" : "输出",
						text: JSON.stringify(parsedOut, null, 2),
						isError: isErr,
					});
				} else {
					sections.push({ kind: "code", label: isErr ? "错误" : "输出", text: model.outputRaw, isError: isErr });
				}
			}
			return sections;
		}

		function ToolLeadingGlyph({ state, iconKind }) {
			if (state === "running") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none",
					className: "mbot-tool-spinner", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("circle", { cx: 8, cy: 8, r: 5.8, stroke: "currentColor", strokeWidth: 1.6, opacity: 0.22 }),
						jsxRuntime.jsx("path", { d: "M13.8 8a5.8 5.8 0 0 0-5.8-5.8", stroke: "currentColor", strokeWidth: 1.6, strokeLinecap: "round" }),
					],
				});
			}
			if (state === "error") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("circle", { cx: 8, cy: 8, r: 6, stroke: "currentColor", strokeWidth: 1.4 }),
						jsxRuntime.jsx("path", { d: "M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4", stroke: "currentColor", strokeWidth: 1.4, strokeLinecap: "round" }),
					],
				});
			}
			if (state === "stopped") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("circle", { cx: 8, cy: 8, r: 6, stroke: "currentColor", strokeWidth: 1.4 }),
						jsxRuntime.jsx("rect", { x: 5.7, y: 5.7, width: 4.6, height: 4.6, rx: 0.8, fill: "currentColor" }),
					],
				});
			}
			switch (iconKind) {
				case "terminal":
					return jsxRuntime.jsx("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: jsxRuntime.jsx("path", { d: "M2.8 4.2l3.6 3.3-3.6 3.3M8 11.4h5.2", stroke: "currentColor", strokeWidth: 1.4, strokeLinecap: "round", strokeLinejoin: "round" }),
					});
				case "read":
					return jsxRuntime.jsxs("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: [
							jsxRuntime.jsx("path", { d: "M4 2.4h5.4l2.8 2.8v8.4H4z", stroke: "currentColor", strokeWidth: 1.3, strokeLinejoin: "round" }),
							jsxRuntime.jsx("path", { d: "M6 8h4M6 10.6h2.8", stroke: "currentColor", strokeWidth: 1.2, strokeLinecap: "round" }),
						],
					});
				case "edit":
					return jsxRuntime.jsx("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: jsxRuntime.jsx("path", { d: "M10.8 2.8l2.4 2.4-7.2 7.2-3 .6.6-3 7.2-7.2z", stroke: "currentColor", strokeWidth: 1.3, strokeLinejoin: "round" }),
					});
				case "search":
					return jsxRuntime.jsxs("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: [
							jsxRuntime.jsx("circle", { cx: 7.2, cy: 7.2, r: 4.3, stroke: "currentColor", strokeWidth: 1.35 }),
							jsxRuntime.jsx("path", { d: "M10.5 10.5l2.8 2.8", stroke: "currentColor", strokeWidth: 1.35, strokeLinecap: "round" }),
						],
					});
				case "web":
					return jsxRuntime.jsxs("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: [
							jsxRuntime.jsx("circle", { cx: 8, cy: 8, r: 5.5, stroke: "currentColor", strokeWidth: 1.25 }),
							jsxRuntime.jsx("path", { d: "M2.7 8h10.6M8 2.5c1.7 1.6 1.7 9.4 0 11M8 2.5c-1.7 1.6-1.7 9.4 0 11", stroke: "currentColor", strokeWidth: 1.15 }),
						],
					});
				case "switch":
					return jsxRuntime.jsx("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: jsxRuntime.jsx("path", { d: "M3 5.5h9.5m0 0L9.8 3m2.7 2.5L9.8 8M13 10.5H3.5m0 0L6.2 8m-2.7 2.5L6.2 13", stroke: "currentColor", strokeWidth: 1.3, strokeLinecap: "round", strokeLinejoin: "round" }),
					});
				case "attach":
					return jsxRuntime.jsx("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: jsxRuntime.jsx("path", { d: "M11.6 7.4l-4.5 4.5a2.6 2.6 0 0 1-3.7-3.7l5-5a1.75 1.75 0 0 1 2.5 2.5l-4.8 4.8a.9.9 0 0 1-1.3-1.3l4-4", stroke: "currentColor", strokeWidth: 1.3, strokeLinecap: "round" }),
					});
				default:
					return jsxRuntime.jsx("svg", {
						width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
						children: jsxRuntime.jsx("rect", { x: 3.2, y: 3.2, width: 9.6, height: 9.6, rx: 2.2, stroke: "currentColor", strokeWidth: 1.3 }),
					});
			}
		}

		function TruncatedPre({ text, isError }) {
			const [showAll, setShowAll] = react.useState(false);
			const str = String(text ?? "");
			const needsCut = str.length > TOOL_TEXT_PREVIEW_LIMIT && !showAll;
			const shown = needsCut ? `${str.slice(0, TOOL_TEXT_PREVIEW_LIMIT)}\n…` : str;
			return jsxRuntime.jsxs(jsxRuntime.Fragment || react.Fragment, {
				children: [
					jsxRuntime.jsx("pre", {
						className: "mbot-tool-pre",
						"data-error": isError || undefined,
						children: shown,
					}),
					needsCut &&
						jsxRuntime.jsx("button", {
							type: "button",
							className: "mbot-tool-more",
							onClick: () => setShowAll(true),
							children: `显示全部（${str.length.toLocaleString("en-US")} 字符）`,
						}),
				],
			});
		}

		function MbotToolCard({ toolName, block, openFile, inspect }) {
			const [expanded, setExpanded] = react.useState(false);
			const model = react.useMemo(() => deriveMbotToolModel(toolName, block), [toolName, block]);
			const prevStateRef = useRefSafe(model.state);
			useEffectSafe(() => {
				const prev = prevStateRef.current;
				prevStateRef.current = model.state;
				if (model.effectiveName === "switch_workspace" && prev === "running" && model.state !== "running") {
					notifyWorkspaceSwitched?.();
				}
			}, [model.effectiveName, model.state]);
			const open = expanded && model.expandable;
			const sections = react.useMemo(() => (open ? buildExpandedSections(model) : []), [open, model]);
			const wireTitle = model.wrappedViaCallTool
				? `call_tool → ${model.effectiveName}`
				: model.effectiveName || model.rawName || "tool";

			return jsxRuntime.jsxs("div", {
				className: "mbot-tool",
				"data-tool": model.effectiveName || model.rawName,
				"data-state": model.state,
				"data-open": open || undefined,
				children: [
					jsxRuntime.jsxs("button", {
						type: "button",
						className: "mbot-tool-row",
						"data-expandable": String(model.expandable),
						"aria-expanded": model.expandable ? open : undefined,
						title: model.purpose ? `${model.purpose} (${wireTitle})` : wireTitle,
						onClick: () => {
							if (model.expandable) setExpanded((v) => !v);
						},
						children: [
							jsxRuntime.jsx("span", {
								className: "mbot-tool-icon",
								children: jsxRuntime.jsx(ToolLeadingGlyph, { state: model.state, iconKind: model.iconKind }),
							}),
							jsxRuntime.jsx("span", {
								className: "mbot-tool-purpose",
								children: model.headline,
							}),
							model.showBadge &&
								jsxRuntime.jsx("span", {
									className: "mbot-tool-name",
									title: wireTitle,
									children: model.displayTool,
								}),
							model.state === "error" &&
								jsxRuntime.jsx("span", {
									className: "mbot-tool-status",
									"data-kind": "error",
									children: "失败",
								}),
							model.state === "stopped" &&
								jsxRuntime.jsx("span", {
									className: "mbot-tool-status",
									"data-kind": "stopped",
									children: "已中断",
								}),
							model.expandable &&
								jsxRuntime.jsx("span", {
									className: "mbot-tool-chevron",
									"aria-hidden": true,
									children: jsxRuntime.jsx("svg", {
										width: 11, height: 11, viewBox: "0 0 12 12", fill: "none",
										children: jsxRuntime.jsx("path", {
											d: "M4.5 2.5L8 6L4.5 9.5",
											stroke: "currentColor",
											strokeWidth: 1.4,
											strokeLinecap: "round",
											strokeLinejoin: "round",
										}),
									}),
								}),
						],
					}),
					open &&
						jsxRuntime.jsxs("div", {
							className: "mbot-tool-panel",
							children: [
								jsxRuntime.jsxs("div", {
									className: "mbot-tool-panel-head",
									children: [
										jsxRuntime.jsx("span", { className: "mbot-tool-wire", children: wireTitle }),
										model.meta && jsxRuntime.jsx("span", { className: "mbot-tool-meta", children: model.meta }),
										jsxRuntime.jsxs("span", {
											className: "mbot-tool-actions",
											children: [
												model.openablePath &&
													typeof openFile === "function" &&
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-tool-action",
														onClick: () => openFile(model.openablePath),
														children: "在侧边栏打开",
													}),
												typeof inspect === "function" &&
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-tool-action",
														onClick: () => inspect(),
														children: "查看轨迹",
													}),
											],
										}),
									],
								}),
								sections.map((sec, idx) =>
									jsxRuntime.jsxs(
										"div",
										{
											className: "mbot-tool-section",
											children: [
												jsxRuntime.jsx("div", {
													className: "mbot-tool-section-label",
													"data-error": sec.isError || undefined,
													children: sec.label,
												}),
												sec.kind === "purpose"
													? jsxRuntime.jsx("p", { className: "mbot-tool-full-purpose", children: sec.text })
													: jsxRuntime.jsx(TruncatedPre, { text: sec.text, isError: sec.isError }),
											],
										},
										`${sec.label}-${idx}`,
									),
								),
							],
						}),
				],
			});
		}

		function mbotCallName(block) {
			if (!block || typeof block !== "object") return "";
			return "kind" in block ? block.call?.name ?? "" : block.name ?? "";
		}

		const MbotToolCallItem = react.memo
			? react.memo(function MbotToolCallItem({ renderSlot, callId, toolName, block, openFile, cwd, home, inspectCall, loadImage, children }) {
					const owner = react.useMemo(
						() => ({
							callId,
							toolName,
							block,
							openFile,
							cwd,
							home,
							loadImage,
							inspect: typeof inspectCall === "function" ? () => inspectCall(callId) : undefined,
						}),
						[callId, toolName, block, openFile, cwd, home, loadImage, inspectCall],
					);
					const fallback = jsxRuntime.jsx(MbotToolCard, {
						toolName,
						block,
						openFile,
						inspect: owner.inspect,
					});
					return jsxRuntime.jsxs("div", {
						className: "mbot-tool-tree",
						"data-chat-anchor-key": `call:${callId}`,
						"data-chat-call-id": callId,
						children: [
							typeof renderSlot === "function"
								? renderSlot("tool.call.toolview", owner, { entryKey: toolName, fallback })
								: fallback,
							children,
						],
					});
				})
			: function MbotToolCallItem(props) {
					return jsxRuntime.jsx(MbotToolCard, props);
				};

		function MbotToolCallBranch({ renderSlot, block, cwd, home, openFile, inspectCall, loadImage }) {
			const subCalls = Array.isArray(block?.subCalls) ? block.subCalls : [];
			return jsxRuntime.jsx(MbotToolCallItem, {
				renderSlot,
				callId: block.callId,
				toolName: mbotCallName(block),
				block,
				openFile,
				cwd,
				home,
				inspectCall,
				loadImage,
				children:
					subCalls.length > 0
						? jsxRuntime.jsx("div", {
								className: "mbot-tool-subcalls",
								"data-subcalls": true,
								children: subCalls.map((child) =>
									jsxRuntime.jsx(
										MbotToolCallBranch,
										{
											renderSlot,
											block: child,
											cwd,
											home,
											openFile,
											inspectCall,
											loadImage,
										},
										child.callId,
									),
								),
							})
						: null,
			});
		}

		function installCompactToolCalls(ctx) {
			function MbotToolCallTree({ renderSlot, node, cwd, openFile, inspectCall, loadImage }) {
				const block = node?.data?.root;
				if (!block) return null;
				const home = ctx.get?.("remote")?.$host?.home;
				return jsxRuntime.jsx(MbotToolCallBranch, {
					renderSlot,
					block,
					cwd,
					home,
					openFile,
					inspectCall,
					loadImage,
				});
			}
			ctx.effect(
				() =>
					ctx.slots.inject("conversation.chat.node", () =>
						ctx.slots.register(
							{
								name: "conversation.chat.node",
								key: "tool-call",
								locale: "conversation",
								children: {
									"tool.call.toolview": {
										kind: "keyed",
										scope: "session",
									},
								},
							},
							MbotToolCallTree,
						),
					),
				"lab-mbot: compact purpose-first tool-call tree",
			);
		}

		const inject = ["slots", "sessions"];

		function apply(ctx) {
			ensureMobileStyles();
			applyBrand(ctx);
			setupMobileDrawer();
			installLocaleOverrides(ctx);
			installCommandViewCleanup(ctx);
			installCompactToolCalls(ctx);
			installChatFileMentions(ctx);
			installDefaultSessionNavigation(ctx);
			const wsStore = createWorkspaceTagStore(ctx);
			notifyWorkspaceSwitched = () => wsStore.scheduleAfterSwitch();
			ctx.effect(
				() => () => {
					notifyWorkspaceSwitched = null;
					wsStore.dispose();
				},
				"lab-mbot: workspace tag store lifecycle",
			);
			installWorkspaceTags(ctx, wsStore);
			ctx.effect(() => {
				try {
					return installWorkspaceRootLabel(ctx, wsStore);
				} catch {
					return undefined;
				}
			}, "lab-mbot: workspace root header label");
		}

		exports._deriveMbotToolModel = deriveMbotToolModel;
		exports._buildExpandedSections = buildExpandedSections;
		exports._deriveWorkspaceTagView = deriveWorkspaceTagView;
		exports._resolveSidebarRowSessionId = resolveSidebarRowSessionId;

		exports.apply = apply;
		exports.inject = inject;
		return module.exports;
	},
});
