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
		const REACT_OBJECT_COMPONENT_TYPES = new Set([
			Symbol.for("react.memo"),
			Symbol.for("react.forward_ref"),
			Symbol.for("react.lazy"),
		]);
		const isReactComponent = (c) =>
			typeof c === "function" ||
			(typeof c === "object" && c !== null && REACT_OBJECT_COMPONENT_TYPES.has(c.$$typeof));
		let nativeMarkdownText = null;
		try {
			const prim = require("@deepseek-ai/dsh-client-ui-primitives");
			if (isReactComponent(prim?.MarkdownText)) {
				nativeMarkdownText = prim.MarkdownText;
			}
		} catch {
			nativeMarkdownText = null;
		}
		const DigestMarkdownBoundary =
			typeof react.Component === "function"
				? class DigestMarkdownBoundary extends react.Component {
						constructor(props) {
							super(props);
							this.state = { hasError: false };
						}
						static getDerivedStateFromError() {
							return { hasError: true };
						}
						componentDidUpdate(prevProps) {
							if (this.state.hasError && prevProps.text !== this.props.text) {
								this.setState({ hasError: false });
							}
						}
						render() {
							if (this.state.hasError) {
								return jsxRuntime.jsx("pre", {
									className: "mbot-digest-raw",
									children: this.props.text,
								});
							}
							return this.props.children;
						}
					}
				: null;
		const DIGEST_MARKDOWN_LABELS = {
			code: { copyLabel: "复制", copiedLabel: "已复制" },
			footnotes: "脚注",
		};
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
/* ── 个人助手形态：置顶唯一「主对话」+ 紧凑「＋」新话题 + 隐藏「对话|轨迹」标签栏 ── */
[class*="_newSession"] { display: none !important; }
[class*="_collapsed"] [class*="_newSession"] { display: flex !important; }
[class*="_sessionRow"][data-mbot-main-dup="true"] { display: none !important; }
[class*="_sessionRow"][data-mbot-main="true"] > [class*="_rowActions"] { display: none !important; }
[class*="_sessionRow"][data-mbot-main="true"]:hover > [class*="_time"] { display: inline !important; }
.mbot-main-dock {
	flex: none;
	display: flex;
	flex-direction: column;
	padding-bottom: 10px;
	margin: 2px 0 6px;
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
}
.mbot-main-btn {
	appearance: none;
	box-sizing: border-box;
	width: 100%;
	height: 38px;
	padding: 0 10px;
	border-radius: 10px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	background: var(--dsw-alias-button-elevated-fill, rgba(128, 128, 128, 0.06));
	color: var(--dsw-alias-label-primary, inherit);
	font: inherit;
	font-size: 14px;
	font-weight: 500;
	line-height: 20px;
	display: flex;
	align-items: center;
	gap: 7px;
	cursor: pointer;
	text-align: left;
	user-select: none;
	transition: background-color 0.14s ease, border-color 0.14s ease;
}
.mbot-main-btn:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.12));
}
.mbot-main-btn[aria-current="page"] {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.14));
	border-color: var(--mbot-ws-border);
}
.mbot-main-glyph {
	flex: none;
	width: 16px;
	height: 16px;
	display: grid;
	place-items: center;
	color: var(--mbot-logo-crema);
}
.mbot-main-dot {
	width: 7px;
	height: 7px;
	border-radius: 50%;
	background: var(--dsw-alias-state-business-primary, #3b82f6);
	box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.22);
}
.mbot-main-title {
	flex: 1;
	min-width: 0;
	overflow: hidden;
	text-overflow: ellipsis;
	white-space: nowrap;
}
.mbot-main-ws {
	flex: none;
	box-sizing: border-box;
	display: inline-block;
	height: 17px;
	max-width: 66px;
	padding: 0 5px;
	border-radius: 4px;
	border: 0.5px solid var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 10px;
	font-weight: 500;
	line-height: 16px;
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.mbot-main-ws[data-offline="true"] {
	border-color: var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
}
.mbot-main-time {
	flex: none;
	font-size: 11.5px;
	font-weight: 400;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	white-space: nowrap;
}
[class*="_collapsed"] .mbot-main-dock {
	border-bottom: none;
	padding-bottom: 0;
	margin: 0 0 8px;
}
[class*="_collapsed"] .mbot-main-btn {
	width: 36px;
	height: 36px;
	padding: 0;
	justify-content: center;
	border-color: transparent;
	background: transparent;
}
[class*="_collapsed"] .mbot-main-btn[aria-current="page"],
[class*="_collapsed"] .mbot-main-btn:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.14));
}
[class*="_collapsed"] .mbot-main-title,
[class*="_collapsed"] .mbot-main-ws,
[class*="_collapsed"] .mbot-main-time { display: none !important; }
.mbot-new-topic-btn {
	appearance: none;
	border: none;
	background: transparent;
	color: var(--dsw-alias-label-secondary, inherit);
	width: 28px;
	height: 28px;
	border-radius: 50%;
	padding: 0;
	flex: none;
	display: inline-flex;
	align-items: center;
	justify-content: center;
	cursor: pointer;
	transition: background-color 0.12s ease, opacity 0.12s ease;
}
.mbot-new-topic-btn:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.14));
	color: var(--dsw-alias-label-primary, inherit);
}
[class*="_sectionHeader"]:has([class*="_searchExpanded"]) .mbot-new-topic-btn,
[class*="_rail"] .mbot-new-topic-btn {
	display: none !important;
}
/* 隐藏顶部「对话 | 轨迹」标签栏，收紧 header 高度；轨迹改由右上角轻量按钮切换 */
header[class*="_header"] > [role="tablist"] { display: none !important; }
header[class*="_header"]:has(> [role="tablist"]) {
	min-height: 50px;
	padding-top: 10px;
	padding-bottom: 10px;
}
.mbot-traj-toggle {
	appearance: none;
	box-sizing: border-box;
	height: 26px;
	padding: 0 8px;
	border-radius: 7px;
	border: 0.5px solid transparent;
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font: inherit;
	font-size: 12px;
	line-height: 1;
	display: inline-flex;
	align-items: center;
	gap: 5px;
	cursor: pointer;
	white-space: nowrap;
	transition: background-color 0.12s ease, color 0.12s ease, border-color 0.12s ease;
}
.mbot-traj-toggle:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.12));
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-traj-toggle[aria-pressed="true"] {
	border-color: var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
}
/* ── 主对话跨端来源极淡小标（仅非 Web 渠道显示，不污染复制文本） ── */
[data-chat-flow-kind="user"] [class*="_timeStart"][data-mbot-src]::before {
	content: attr(data-mbot-src);
	display: inline-block;
	margin-right: 6px;
	padding: 0 5px;
	height: 16px;
	line-height: 15px;
	font-size: 10px;
	font-weight: 500;
	border-radius: 4px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	opacity: 0.82;
	vertical-align: 1px;
}
/* ── 统一单行可展开摘要卡（话题结论 / 定时任务 / 后台任务 / 邮件 / 群聊） ── */
.mbot-digest {
	display: flex;
	flex-direction: column;
	min-width: 0;
	margin: 2px 0;
}
.mbot-digest-row {
	appearance: none;
	box-sizing: border-box;
	width: 100%;
	min-height: 30px;
	padding: 5px 10px;
	border-radius: 8px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.045));
	color: var(--dsw-alias-label-secondary, inherit);
	font: inherit;
	font-size: 12.5px;
	line-height: 18px;
	display: flex;
	align-items: center;
	gap: 7px;
	text-align: left;
	cursor: pointer;
	transition: background-color 0.12s ease, border-color 0.12s ease;
}
.mbot-digest-row:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.1));
}
.mbot-digest-icon {
	flex: none;
	width: 14px;
	height: 14px;
	display: grid;
	place-items: center;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
}
.mbot-digest[data-category="topic"] .mbot-digest-icon { color: var(--mbot-logo-crema); }
.mbot-digest-badge {
	flex: none;
	font-size: 10.5px;
	font-weight: 500;
	line-height: 16px;
	padding: 0 5px;
	border-radius: 4px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.24));
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	white-space: nowrap;
}
.mbot-digest[data-category="topic"] .mbot-digest-badge {
	border-color: var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
}
.mbot-digest-title {
	flex: 0 1 auto;
	max-width: 52%;
	font-weight: 500;
	color: var(--dsw-alias-label-primary, inherit);
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.mbot-digest[data-open="true"] .mbot-digest-title {
	flex: none;
	max-width: none;
}
.mbot-digest-summary {
	flex: 1 1 auto;
	min-width: 0;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.mbot-digest-tail {
	margin-left: auto;
	flex: none;
	display: inline-flex;
	align-items: center;
	gap: 7px;
}
.mbot-digest-status {
	flex: none;
	font-size: 10px;
	line-height: 15px;
	padding: 0 5px;
	border-radius: 4px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	background: rgba(128, 128, 128, 0.12);
}
.mbot-digest-status[data-kind="error"] {
	color: var(--dsw-alias-state-error-primary, #dc2626);
	background: rgba(220, 38, 38, 0.1);
}
.mbot-digest-time {
	flex: none;
	font-size: 11px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font-variant-numeric: tabular-nums;
}
.mbot-digest-chevron {
	flex: none;
	width: 12px;
	height: 12px;
	display: grid;
	place-items: center;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	opacity: 0.65;
	transition: transform 0.14s ease, opacity 0.12s ease;
}
.mbot-digest[data-open="true"] .mbot-digest-chevron { transform: rotate(90deg); opacity: 1; }
.mbot-digest[data-category="cron"] {
	margin: 6px 0;
}
.mbot-digest-body {
	margin: 4px 0 4px 10px;
	padding: 10px 14px;
	border-radius: 8px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.2));
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.045));
	font-size: 13px;
	line-height: 1.6;
	color: var(--dsw-alias-label-primary, inherit);
	overflow-wrap: anywhere;
}
.mbot-digest[data-category="cron"] .mbot-digest-body {
	margin: 6px 0 2px;
	padding: 14px 18px;
	border-radius: 10px;
	font-size: var(--dsh-content-font-size, 14px);
	line-height: 1.65;
	background: transparent;
	border-color: var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
}
.mbot-digest-md > :first-child { margin-top: 0; }
.mbot-digest-md > :last-child { margin-bottom: 0; }
.mbot-digest-body .mbot-digest-md h1,
.mbot-digest-body .mbot-digest-md h2,
.mbot-digest-body .mbot-digest-md h3 { margin: 18px 0 8px; }
.mbot-digest-body .mbot-digest-md h4,
.mbot-digest-body .mbot-digest-md h5,
.mbot-digest-body .mbot-digest-md h6 { margin: 12px 0 6px; }
.mbot-digest-body .mbot-digest-md p,
.mbot-digest-body .mbot-digest-md ul,
.mbot-digest-body .mbot-digest-md ol { margin: 10px 0; }
.mbot-digest-body .mbot-digest-md hr { margin: 18px 0; }
.mbot-digest-lead { margin: 0 0 6px; font-weight: 500; }
.mbot-digest-bullets { margin: 4px 0 0; padding-left: 18px; color: var(--dsw-alias-label-secondary, inherit); }
.mbot-digest-bullets li + li { margin-top: 3px; }
.mbot-digest-raw {
	margin: 0;
	white-space: pre-wrap;
	word-break: break-word;
	font-family: inherit;
	font-size: 12.5px;
	line-height: 1.55;
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-digest-foot {
	margin-top: 8px;
	display: flex;
	align-items: center;
	gap: 8px;
}
/* ── 侧边栏图片预览：默认自适应容器完整展示，点击切换 1:1 原尺寸 ── */
[data-image-preview] {
	width: 100% !important;
	height: 100% !important;
	min-width: 0 !important;
	min-height: 100% !important;
	align-items: center;
	justify-content: center;
	box-sizing: border-box;
}
[data-image-preview] img {
	max-width: 100% !important;
	max-height: 100% !important;
	width: auto !important;
	height: auto !important;
	object-fit: contain;
	cursor: zoom-in;
}
[data-image-preview][data-mbot-zoom="actual"] {
	width: max-content !important;
	height: max-content !important;
}
[data-image-preview][data-mbot-zoom="actual"] img {
	max-width: none !important;
	max-height: none !important;
	cursor: zoom-out;
}
/* ── 交付卡片：隐藏云端无头主机「无桌面」告警与置灰桌面下拉箭头，改放浏览器下载按钮 ── */
div:has(> [data-presented-files-row="true"]) > span:not([data-presented-files-row]):first-child {
	display: none !important;
}
[data-presented-file="true"] button[aria-haspopup="menu"][disabled],
[data-presented-file="true"] div:has(> button[aria-haspopup="menu"][disabled]) {
	display: none !important;
}
.mbot-deliv-dl {
	position: relative;
	z-index: 2;
	display: inline-flex;
	align-items: center;
	justify-content: center;
	gap: 4px;
	height: 28px;
	padding: 0 9px;
	margin-left: 6px;
	border-radius: 6px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	background: transparent;
	color: var(--dsw-alias-label-secondary, inherit);
	font-size: 12px;
	font-weight: 500;
	line-height: 1;
	text-decoration: none;
	white-space: nowrap;
	cursor: pointer;
	transition: background-color 0.12s ease, color 0.12s ease, border-color 0.12s ease;
}
.mbot-deliv-dl:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.12));
	color: var(--dsw-alias-label-primary, inherit);
	border-color: var(--dsw-alias-border-l3, rgba(128, 128, 128, 0.42));
}
/* ── 侧边栏非文本/Office 二进制文件信息卡 ── */
.mbot-binary-wrap {
	box-sizing: border-box;
	width: 100%;
	min-height: 100%;
	display: flex;
	align-items: center;
	justify-content: center;
	padding: 28px 20px;
}
.mbot-binary-card {
	box-sizing: border-box;
	width: 100%;
	max-width: 380px;
	padding: 24px 22px;
	border-radius: 12px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.24));
	background: var(--dsw-alias-bg-layer-1, rgba(128, 128, 128, 0.06));
	display: flex;
	flex-direction: column;
	align-items: center;
	text-align: center;
	gap: 10px;
}
.mbot-binary-badge {
	display: inline-flex;
	align-items: center;
	justify-content: center;
	padding: 3px 10px;
	border-radius: 6px;
	border: 0.5px solid var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-size: 11px;
	font-weight: 600;
	letter-spacing: 0.04em;
}
.mbot-binary-name {
	margin: 2px 0 0;
	font-size: 15px;
	font-weight: 600;
	color: var(--dsw-alias-label-primary, inherit);
	word-break: break-all;
}
.mbot-binary-meta {
	font-size: 12px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	word-break: break-all;
}
.mbot-binary-hint {
	margin: 4px 0 6px;
	font-size: 12.5px;
	line-height: 1.55;
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-binary-btn {
	appearance: none;
	display: inline-flex;
	align-items: center;
	justify-content: center;
	gap: 6px;
	height: 34px;
	padding: 0 16px;
	border-radius: 8px;
	border: 0.5px solid var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font: inherit;
	font-size: 13px;
	font-weight: 500;
	cursor: pointer;
	transition: filter 0.12s ease, opacity 0.12s ease;
}
.mbot-binary-btn:hover { filter: brightness(1.06); }
/* ── 侧边栏纯前端 Office 预览器（PPTX / DOCX / XLSX） ── */
.mbot-office-root {
	box-sizing: border-box;
	width: 100%;
	height: 100%;
	min-height: 0;
	display: flex;
	flex-direction: column;
	overflow: hidden;
	background: var(--dsw-alias-bg-base, transparent);
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-office-bar {
	box-sizing: border-box;
	flex: none;
	min-height: 38px;
	display: flex;
	align-items: center;
	justify-content: space-between;
	flex-wrap: wrap;
	gap: 6px 10px;
	padding: 5px 12px;
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.24));
	background: var(--dsw-alias-bg-layer-1, rgba(128, 128, 128, 0.05));
	font-size: 12px;
}
.mbot-office-bar-left,
.mbot-office-bar-right {
	display: inline-flex;
	align-items: center;
	gap: 6px;
	min-width: 0;
	flex-wrap: wrap;
}
.mbot-office-pill {
	display: inline-flex;
	align-items: center;
	justify-content: center;
	height: 20px;
	padding: 0 7px;
	border-radius: 5px;
	font-size: 10.5px;
	font-weight: 600;
	letter-spacing: 0.04em;
	flex: none;
}
.mbot-office-pill--pptx {
	background: rgba(234, 88, 12, 0.14);
	color: #ea580c;
	border: 0.5px solid rgba(234, 88, 12, 0.34);
}
.mbot-office-pill--docx {
	background: rgba(37, 99, 235, 0.14);
	color: #2563eb;
	border: 0.5px solid rgba(37, 99, 235, 0.34);
}
.mbot-office-pill--xlsx {
	background: rgba(22, 163, 74, 0.14);
	color: #16a34a;
	border: 0.5px solid rgba(22, 163, 74, 0.34);
}
:root[data-theme="dark"] .mbot-office-pill--pptx,
html.dark .mbot-office-pill--pptx {
	color: #fb923c;
}
:root[data-theme="dark"] .mbot-office-pill--docx,
html.dark .mbot-office-pill--docx {
	color: #60a5fa;
}
:root[data-theme="dark"] .mbot-office-pill--xlsx,
html.dark .mbot-office-pill--xlsx {
	color: #4ade80;
}
.mbot-office-meta {
	font-size: 11.5px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.mbot-office-seg {
	display: inline-flex;
	align-items: center;
	border-radius: 6px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	overflow: hidden;
	background: transparent;
}
.mbot-office-seg-btn {
	appearance: none;
	border: none;
	background: transparent;
	color: var(--dsw-alias-label-secondary, inherit);
	height: 24px;
	padding: 0 8px;
	font: inherit;
	font-size: 11.5px;
	cursor: pointer;
	transition: background 0.12s ease, color 0.12s ease;
}
.mbot-office-seg-btn[data-active="true"] {
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-weight: 500;
}
.mbot-office-btn {
	appearance: none;
	display: inline-flex;
	align-items: center;
	justify-content: center;
	gap: 4px;
	height: 24px;
	padding: 0 8px;
	border-radius: 6px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	background: transparent;
	color: var(--dsw-alias-label-secondary, inherit);
	font: inherit;
	font-size: 11.5px;
	cursor: pointer;
	white-space: nowrap;
	transition: background 0.12s ease, border-color 0.12s ease, color 0.12s ease;
}
.mbot-office-btn:hover:not(:disabled) {
	background: var(--dsw-alias-bg-hover, rgba(128, 128, 128, 0.12));
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-office-btn:disabled {
	opacity: 0.42;
	cursor: default;
}
.mbot-office-btn--primary {
	border-color: var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-weight: 500;
}
.mbot-office-btn--primary:hover:not(:disabled) {
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	filter: brightness(1.06);
}
.mbot-office-page-num {
	font-size: 11.5px;
	font-variant-numeric: tabular-nums;
	color: var(--dsw-alias-label-secondary, inherit);
	min-width: 44px;
	text-align: center;
}
.mbot-office-stage {
	box-sizing: border-box;
	flex: 1 1 auto;
	min-height: 0;
	overflow: auto;
	position: relative;
}
.mbot-office-stage--pptx {
	padding: 16px 14px 28px;
	background: var(--dsw-alias-bg-layer-1, rgba(128, 128, 128, 0.05));
}
.mbot-office-stage--pptx .pptx-preview-wrapper {
	background: transparent !important;
	margin: 0 auto !important;
	overflow: visible !important;
}
.mbot-office-stage--pptx .pptx-preview-slide-wrapper {
	border-radius: 6px;
	box-shadow: 0 2px 12px rgba(0, 0, 0, 0.14), 0 0 0 0.5px rgba(128, 128, 128, 0.28);
	margin: 0 auto 16px !important;
	color: #1a1a1a;
}
.mbot-pptx-caption {
	text-align: center;
	font-size: 11px;
	font-variant-numeric: tabular-nums;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	margin: 0 0 6px;
}
.mbot-office-stage--docx {
	padding: 16px 12px 28px;
	background: var(--dsw-alias-bg-layer-1, rgba(128, 128, 128, 0.05));
}
.mbot-docx-outer {
	margin: 0 auto;
	position: relative;
}
.mbot-docx-inner {
	transform-origin: top left;
}
.mbot-office-stage--docx .mbot-docx-wrapper {
	background: transparent !important;
	padding: 0 !important;
	display: flex !important;
	flex-direction: column;
	align-items: center;
	gap: 14px;
}
.mbot-office-stage--docx .mbot-docx-wrapper > section.mbot-docx {
	background: #ffffff !important;
	color: #1a1a1a !important;
	border-radius: 4px;
	box-shadow: 0 2px 12px rgba(0, 0, 0, 0.14), 0 0 0 0.5px rgba(128, 128, 128, 0.25) !important;
	margin: 0 !important;
}
.mbot-xlsx-tabs {
	flex: none;
	display: flex;
	align-items: center;
	gap: 4px;
	padding: 6px 12px;
	overflow-x: auto;
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	background: var(--dsw-alias-bg-base, transparent);
}
.mbot-xlsx-tab {
	appearance: none;
	border: 0.5px solid transparent;
	border-radius: 6px;
	background: transparent;
	color: var(--dsw-alias-label-secondary, inherit);
	padding: 3px 10px;
	font: inherit;
	font-size: 12px;
	cursor: pointer;
	white-space: nowrap;
}
.mbot-xlsx-tab:hover {
	background: var(--dsw-alias-bg-hover, rgba(128, 128, 128, 0.1));
}
.mbot-xlsx-tab[data-active="true"] {
	border-color: var(--mbot-ws-border);
	background: var(--mbot-ws-bg);
	color: var(--mbot-ws-fg);
	font-weight: 500;
}
.mbot-office-stage--xlsx {
	padding: 0;
}
.mbot-xlsx-table {
	border-collapse: separate;
	border-spacing: 0;
	width: max-content;
	min-width: 100%;
	font-size: 12.5px;
	line-height: 1.45;
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-xlsx-table thead th {
	position: sticky;
	top: 0;
	z-index: 2;
	background: var(--dsw-alias-bg-layer-1, #f4f4f5);
	color: var(--dsw-alias-label-tertiary, #71717a);
	font-weight: 500;
	font-size: 11px;
	text-align: center;
	padding: 5px 10px;
	border-right: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	user-select: none;
}
.mbot-xlsx-table thead th.mbot-xlsx-corner {
	left: 0;
	z-index: 3;
	min-width: 42px;
}
.mbot-xlsx-table tbody th.mbot-xlsx-rownum {
	position: sticky;
	left: 0;
	z-index: 1;
	background: var(--dsw-alias-bg-layer-1, #f4f4f5);
	color: var(--dsw-alias-label-tertiary, #71717a);
	font-weight: 400;
	font-size: 11px;
	font-variant-numeric: tabular-nums;
	text-align: right;
	padding: 4px 8px;
	min-width: 42px;
	border-right: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.28));
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.16));
	user-select: none;
}
:root[data-theme="dark"] .mbot-xlsx-table thead th,
:root[data-theme="dark"] .mbot-xlsx-table tbody th.mbot-xlsx-rownum,
html.dark .mbot-xlsx-table thead th,
html.dark .mbot-xlsx-table tbody th.mbot-xlsx-rownum {
	background: var(--dsw-alias-bg-layer-2, #1f1f23);
}
.mbot-xlsx-table tbody td {
	padding: 5px 10px;
	max-width: 360px;
	white-space: pre-wrap;
	word-break: break-word;
	vertical-align: top;
	border-right: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.16));
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.16));
}
.mbot-xlsx-table tbody tr:hover td {
	background: var(--dsw-alias-bg-hover, rgba(128, 128, 128, 0.07));
}
.mbot-xlsx-more {
	display: flex;
	align-items: center;
	justify-content: center;
	gap: 10px;
	padding: 12px 16px;
	font-size: 12px;
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-office-state {
	box-sizing: border-box;
	width: 100%;
	min-height: 220px;
	display: flex;
	flex-direction: column;
	align-items: center;
	justify-content: center;
	gap: 10px;
	padding: 32px 20px;
	font-size: 12.5px;
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-office-spinner {
	width: 22px;
	height: 22px;
	border-radius: 50%;
	border: 2px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.25));
	border-top-color: var(--mbot-ws-fg, currentColor);
	animation: mbot-tool-spin 0.8s linear infinite;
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
/* lab-mbot 注入的上下文通知（后台任务完成等）：不显示小圆点，也不露插件名 lab-mbot；摘要行自己说清是什么。
   data-mbot-notice 由 installContextNoticeTagging 给行打上（源的 data-context-source 恒为 true，文字才是插件名）。 */
[data-disclosure-row][data-mbot-notice="1"] > [aria-hidden="true"] { display: none !important; }
[data-disclosure-row][data-mbot-notice="1"] > [data-context-source] { display: none !important; }
[data-disclosure-row][data-mbot-notice="1"] > [data-context-summary] { margin-left: 8px; }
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
			const isMain = typeof raw.isMain === "boolean" ? raw.isMain : undefined;
			const threadId = typeof raw.threadId === "string" ? raw.threadId.trim() : undefined;
			if (mode === "remote" && login) {
				const online = typeof raw.online === "boolean" ? raw.online : null;
				return { mode: "remote", login, root, online, isMain, threadId };
			}
			if (mode === "local") {
				return { mode: "local", login: "", root, online: true, isMain, threadId };
			}
			return null;
		}

		function combineWorkspaceEntry(prev, next) {
			const isMain = next.isMain !== undefined ? next.isMain : Boolean(prev?.isMain);
			const threadId = next.threadId !== undefined ? next.threadId : String(prev?.threadId || "");
			if (next.mode === "remote" && prev?.mode === "remote" && prev.login === next.login) {
				return {
					mode: "remote",
					login: next.login,
					root: next.root || prev.root,
					online: next.online !== null ? next.online : prev.online,
					isMain,
					threadId,
				};
			}
			if (next.mode === "local" && prev?.mode === "local") {
				return { mode: "local", login: "", root: next.root || prev.root, online: true, isMain, threadId };
			}
			return { ...next, isMain, threadId };
		}

		function workspaceEntryEqual(a, b) {
			if (a === b) return true;
			if (!a || !b) return false;
			return (
				a.mode === b.mode &&
				a.login === b.login &&
				a.root === b.root &&
				a.online === b.online &&
				Boolean(a.isMain) === Boolean(b.isMain) &&
				String(a.threadId || "") === String(b.threadId || "")
			);
		}

		/** 共享轻量工作区与主对话元数据 store（供侧栏置顶主对话、远程胶囊、HoverCard 与顶部标签共用）。 */
		function createWorkspaceTagStore(ctx) {
			const bySession = new Map();
			const probedAt = new Map();
			const listeners = new Set();
			let inflightAll = null;
			let lastAllAt = 0;
			let disposed = false;
			let resolveReady;
			let readySettled = false;
			const ready = new Promise((resolve) => {
				resolveReady = () => {
					if (readySettled) return;
					readySettled = true;
					resolve();
				};
			});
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
				const merged = combineWorkspaceEntry(prev, next);
				if (workspaceEntryEqual(prev, merged)) return false;
				bySession.set(id, merged);
				emit();
				return true;
			};

			const refreshAll = async ({ force = false } = {}) => {
				if (disposed || typeof fetch !== "function") {
					resolveReady();
					return;
				}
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
							const merged = combineWorkspaceEntry(prev, next);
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
						resolveReady();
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
				ready,
				get(sid) {
					return bySession.get(String(sid || "").trim()) ?? null;
				},
				getMainSessionId() {
					for (const [sid, entry] of bySession.entries()) {
						if (entry?.isMain) return sid;
					}
					return "";
				},
				findSessionByThreadId(threadId) {
					const tid = String(threadId || "").trim();
					if (!tid) return "";
					for (const [sid, entry] of bySession.entries()) {
						if (entry?.threadId === tid) return sid;
					}
					return "";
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
					resolveReady();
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

		const CHANNEL_BADGE_LABELS = {
			feishu: "飞书",
			cli: "CLI",
			shuiyuan: "水源",
			mcp: "MCP",
			telegram: "Telegram",
			qq: "QQ",
			email: "邮件",
		};

		/** 从镜像 `user/message` id (`mbot-src-<channel>-<uuid>`) 提取跨端来源短标签（Web 自身返回空）。 */
		function extractChannelBadgeFromId(messageId) {
			const text = String(messageId || "").trim();
			if (!text.startsWith("mbot-src-")) return "";
			const rest = text.slice("mbot-src-".length);
			const cut = rest.indexOf("-");
			if (cut <= 0) return "";
			const ch = rest.slice(0, cut).toLowerCase();
			if (ch === "dsh" || ch === "web") return "";
			return CHANNEL_BADGE_LABELS[ch] || ch.toUpperCase();
		}

		function formatCompactRelativeTime(tsMs, nowMs = Date.now()) {
			const n = Number(tsMs);
			if (!Number.isFinite(n) || n <= 0) return "";
			const diffSec = Math.max(0, Math.floor((nowMs - n) / 1000));
			if (diffSec < 60) return "刚刚";
			const diffMin = Math.floor(diffSec / 60);
			if (diffMin < 60) return `${diffMin}分钟`;
			const diffHr = Math.floor(diffMin / 60);
			if (diffHr < 24) return `${diffHr}小时`;
			const diffDay = Math.floor(diffHr / 24);
			if (diffDay < 30) return `${diffDay}天`;
			const diffMon = Math.floor(diffDay / 30);
			return `${diffMon}月`;
		}

		function formatClockHHMM(tsMs) {
			const n = Number(tsMs);
			if (!Number.isFinite(n) || n <= 0) return "";
			try {
				const d = new Date(n);
				const now = new Date();
				const hh = String(d.getHours()).padStart(2, "0");
				const mm = String(d.getMinutes()).padStart(2, "0");
				if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) {
					return `${hh}:${mm}`;
				}
				return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
			} catch {
				return "";
			}
		}

		function resolveUserFlowMessageId(el) {
			if (!el || typeof el !== "object") return "";
			try {
				const keys = Object.keys(el);
				const fiberKey = keys.find(
					(k) => k.startsWith("__reactFiber$") || k.startsWith("__reactInternalInstance$"),
				);
				if (!fiberKey) return "";
				let cur = el[fiberKey];
				for (let hops = 0; hops < 10 && cur; hops += 1) {
					const data = cur.memoizedProps?.node?.data ?? cur.memoizedProps?.data;
					if (typeof data?.id === "string" && data.id) return data.id;
					cur = cur.return;
				}
			} catch {
				/* ignore */
			}
			return "";
		}

		const DIGEST_CATEGORY_META = {
			topic: { label: "话题结论" },
			cron: { label: "定时任务" },
			job: { label: "后台任务" },
			wake: { label: "定时唤醒" },
			subagent: { label: "子任务" },
			email: { label: "邮件" },
			space: { label: "群聊" },
		};

		function stripMarkdownForPreview(text) {
			return String(text ?? "")
				.replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
				.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
				.replace(/`([^`]+)`/g, "$1")
				.replace(/(^|\n)\s{0,3}#{1,6}\s+/g, "$1")
				.replace(/(\*\*|__|\*|~~)/g, "")
				.replace(/\s+/g, " ")
				.trim();
		}

		/** 解析 `command/run`+`command/done` (`name="mbot-digest"`) 为单行可展开摘要卡模型。 */
		function parseDigestCommandNode(node) {
			if (!node || typeof node !== "object") return null;
			let meta = {};
			if (typeof node.args === "string" && node.args.trim().startsWith("{")) {
				try {
					const parsed = JSON.parse(node.args);
					if (parsed && typeof parsed === "object") meta = parsed;
				} catch {
					meta = {};
				}
			}
			const category = String(meta.category || "topic").trim().toLowerCase() || "topic";
			const catMeta = DIGEST_CATEGORY_META[category] || { label: "摘要" };
			const title = String(meta.title || catMeta.label).trim() || catMeta.label;
			const rawBody = String(node.outcome?.text || "").trim();
			const firstCleanLine =
				rawBody
					.split(/\r?\n/)
					.map((l) => stripMarkdownForPreview(l))
					.find(Boolean) || "";
			const summary = stripMarkdownForPreview(meta.summary || "") || firstCleanLine || title;
			const bullets = Array.isArray(meta.bullets)
				? meta.bullets.map((b) => String(b ?? "").trim()).filter(Boolean)
				: [];
			const status = String(meta.status || (node.outcome?.kind === "error" ? "failed" : "finished"))
				.trim()
				.toLowerCase();
			const isError = node.outcome?.kind === "error" || (Boolean(status) && !["finished", "ok", "success", "completed", "archived", "updated", "cancelled"].includes(status));
			const statusLabel =
				status === "timed_out"
					? "超时"
					: status === "cancelled"
						? "已取消"
						: isError
							? "失败"
							: status === "archived"
								? "已归档"
								: status === "updated"
									? "已更新"
									: "";
			const sourceThreadId = String(meta.sourceThreadId || "").trim();
			const sourceRef = String(meta.sourceRef || "").trim();
			const time = Number(meta.time ?? node.time ?? 0) || 0;
			const summaryDuplicatesTitle = summary === title;
			return {
				category,
				badge: catMeta.label,
				title,
				summary: summaryDuplicatesTitle ? "" : summary,
				fullSummary: summary,
				bullets,
				rawBody,
				status,
				statusLabel,
				isError,
				sourceThreadId,
				sourceRef,
				time,
			};
		}

		function DigestCategoryGlyph({ category }) {
			if (category === "cron") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("circle", { cx: 8, cy: 8, r: 5.75, stroke: "currentColor", strokeWidth: 1.3 }),
						jsxRuntime.jsx("path", { d: "M8 4.8V8.2L10.3 9.6", stroke: "currentColor", strokeWidth: 1.3, strokeLinecap: "round", strokeLinejoin: "round" }),
					],
				});
			}
			if (category === "wake") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("circle", { cx: 8, cy: 8.6, r: 4.9, stroke: "currentColor", strokeWidth: 1.3 }),
						jsxRuntime.jsx("path", { d: "M8 6V8.8L9.9 9.9M3.2 4.2L5 2.7M12.8 4.2L11 2.7", stroke: "currentColor", strokeWidth: 1.3, strokeLinecap: "round", strokeLinejoin: "round" }),
					],
				});
			}
			if (category === "job") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("rect", { x: 2.2, y: 3, width: 11.6, height: 10, rx: 1.8, stroke: "currentColor", strokeWidth: 1.3 }),
						jsxRuntime.jsx("path", { d: "M5 6.4L7.2 8.2L5 10M8.4 10H11", stroke: "currentColor", strokeWidth: 1.3, strokeLinecap: "round", strokeLinejoin: "round" }),
					],
				});
			}
			if (category === "subagent") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("circle", { cx: 4.5, cy: 4, r: 1.6, stroke: "currentColor", strokeWidth: 1.25 }),
						jsxRuntime.jsx("circle", { cx: 11.5, cy: 4, r: 1.6, stroke: "currentColor", strokeWidth: 1.25 }),
						jsxRuntime.jsx("circle", { cx: 8, cy: 12, r: 1.6, stroke: "currentColor", strokeWidth: 1.25 }),
						jsxRuntime.jsx("path", { d: "M4.5 5.6V7.5C4.5 8.6 8 8.8 8 10.4M11.5 5.6V7.5C11.5 8.6 8 8.8 8 10.4", stroke: "currentColor", strokeWidth: 1.25, strokeLinecap: "round" }),
					],
				});
			}
			if (category === "email") {
				return jsxRuntime.jsxs("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: [
						jsxRuntime.jsx("rect", { x: 2, y: 3.5, width: 12, height: 9, rx: 1.5, stroke: "currentColor", strokeWidth: 1.3 }),
						jsxRuntime.jsx("path", { d: "M2.6 4.4L8 8.6L13.4 4.4", stroke: "currentColor", strokeWidth: 1.3, strokeLinecap: "round", strokeLinejoin: "round" }),
					],
				});
			}
			if (category === "space") {
				return jsxRuntime.jsx("svg", {
					width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
					children: jsxRuntime.jsx("path", { d: "M3 4.2C3 3.4 3.6 2.8 4.4 2.8H11.6C12.4 2.8 13 3.4 13 4.2V9.6C13 10.4 12.4 11 11.6 11H6.6L3.6 13.3V11H4.4C3.6 11 3 10.4 3 9.6V4.2Z", stroke: "currentColor", strokeWidth: 1.3, strokeLinejoin: "round" }),
				});
			}
			return jsxRuntime.jsxs("svg", {
				width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
				children: [
					jsxRuntime.jsx("path", { d: "M4 3.5H12M4 7.5H10.5M4 11.5H8.5", stroke: "currentColor", strokeWidth: 1.35, strokeLinecap: "round" }),
					jsxRuntime.jsx("circle", { cx: 12, cy: 11.5, r: 1.4, fill: "currentColor" }),
				],
			});
		}

		/** 顶部右上角 `conversation.session.header.utilities` 轨迹切换按钮（替代常驻「对话 | 轨迹」标签栏）。 */
		function installTrajectoryToggle(ctx) {
			function MbotTrajectoryToggle() {
				const btnRef = useRefSafe(null);
				const [state, setState] = react.useState({ visible: false, isTrajectory: false });
				useEffectSafe(() => {
					if (typeof document === "undefined") return undefined;
					const sync = () => {
						const header = btnRef.current?.closest?.("header");
						if (!header) return;
						const tabs = header.querySelectorAll('[role="tablist"] [role="tab"]');
						if (tabs.length < 2) {
							setState((prev) => (prev.visible ? { visible: false, isTrajectory: false } : prev));
							return;
						}
						const isTraj = tabs[1].getAttribute("aria-selected") === "true";
						setState((prev) =>
							prev.visible === true && prev.isTrajectory === isTraj ? prev : { visible: true, isTrajectory: isTraj },
						);
					};
					sync();
					const header = btnRef.current?.closest?.("header");
					const obs = header && typeof MutationObserver === "function" ? new MutationObserver(sync) : null;
					obs?.observe(header, { subtree: true, attributes: true, attributeFilter: ["aria-selected"], childList: true });
					return () => obs?.disconnect();
				}, []);

				const onToggle = () => {
					const header = btnRef.current?.closest?.("header");
					const tabs = header?.querySelectorAll?.('[role="tablist"] [role="tab"]');
					if (!tabs || tabs.length < 2) return;
					const nextIdx = tabs[1].getAttribute("aria-selected") === "true" ? 0 : 1;
					tabs[nextIdx]?.click?.();
				};

				return jsxRuntime.jsxs("button", {
					ref: btnRef,
					type: "button",
					className: "mbot-traj-toggle",
					style: state.visible ? undefined : { display: "none" },
					"aria-pressed": state.isTrajectory,
					title: state.isTrajectory ? "返回对话视图" : "查看执行轨迹",
					onClick: onToggle,
					children: [
						jsxRuntime.jsx("svg", {
							width: 13, height: 13, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
							children: jsxRuntime.jsx("path", {
								d: "M2.5 4.5H6.5M2.5 8H10.5M2.5 11.5H13.5",
								stroke: "currentColor",
								strokeWidth: 1.35,
								strokeLinecap: "round",
							}),
						}),
						jsxRuntime.jsx("span", { children: state.isTrajectory ? "返回对话" : "轨迹" }),
					],
				});
			}

			ctx.effect(
				() =>
					ctx.slots.inject("conversation.session.header.utilities", () =>
						ctx.slots.register(
							{
								name: "conversation.session.header.utilities",
								id: "mbot-trajectory-toggle",
								order: 10,
							},
							MbotTrajectoryToggle,
						),
					),
				"lab-mbot: compact trajectory view toggle",
			);
		}

		/** 注册 `mbot-digest` 命令视图：定时任务默认展开并渲染原生 Markdown，其余摘要卡默认单行折叠。 */
		function installDigestCardView(ctx, wsStore) {
			const MAX_INLINE_CHARS = 50_000;
			function MbotDigestCard({ node }) {
				const model = react.useMemo(() => parseDigestCommandNode(node), [node]);
				const defaultOpen = model?.category === "cron";
				const [open, setOpen] = react.useState(defaultOpen);
				const [showAll, setShowAll] = react.useState(false);
				const [, setWsTick] = react.useState(0);
				const sourceThreadId = model?.sourceThreadId || "";
				useEffectSafe(() => {
					if (!sourceThreadId) return undefined;
					return wsStore.subscribe(() => setWsTick((n) => n + 1));
				}, [sourceThreadId]);
				if (!model) return null;
				const timeStr = formatClockHHMM(model.time);
				const targetSid = model.sourceThreadId ? wsStore.findSessionByThreadId(model.sourceThreadId) : "";
				const showBullets = model.bullets.length > 0;
				const rawText = model.rawBody || model.fullSummary;
				const needsCut = !showBullets && !showAll && rawText.length > MAX_INLINE_CHARS;
				const shownRaw = needsCut ? `${rawText.slice(0, MAX_INLINE_CHARS)}…` : rawText;
				const showHeaderSummary = Boolean(model.summary) && !(open && !showBullets);
				const MarkdownText = !showBullets ? nativeMarkdownText : null;
				const markdownNode = MarkdownText
					? jsxRuntime.jsx(MarkdownText, {
							text: shownRaw,
							labels: DIGEST_MARKDOWN_LABELS,
						})
					: null;

				return jsxRuntime.jsxs("div", {
					className: "mbot-digest",
					"data-category": model.category,
					"data-open": open ? "true" : undefined,
					children: [
						jsxRuntime.jsxs("button", {
							type: "button",
							className: "mbot-digest-row",
							"aria-expanded": open,
							title: model.fullSummary ? `${model.title}：${model.fullSummary}` : model.title,
							onClick: () => setOpen((v) => !v),
							children: [
								jsxRuntime.jsx("span", {
									className: "mbot-digest-icon",
									children: jsxRuntime.jsx(DigestCategoryGlyph, { category: model.category }),
								}),
								jsxRuntime.jsx("span", {
									className: "mbot-digest-badge",
									children: model.badge,
								}),
								jsxRuntime.jsx("span", {
									className: "mbot-digest-title",
									children: model.title,
								}),
								showHeaderSummary &&
									jsxRuntime.jsx("span", {
										className: "mbot-digest-summary",
										children: model.summary,
									}),
								jsxRuntime.jsxs("span", {
									className: "mbot-digest-tail",
									children: [
										model.statusLabel &&
											jsxRuntime.jsx("span", {
												className: "mbot-digest-status",
												"data-kind": model.isError ? "error" : "info",
												children: model.statusLabel,
											}),
										timeStr &&
											jsxRuntime.jsx("span", {
												className: "mbot-digest-time",
												children: timeStr,
											}),
										jsxRuntime.jsx("span", {
											className: "mbot-digest-chevron",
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
							],
						}),
						open &&
							jsxRuntime.jsxs("div", {
								className: "mbot-digest-body",
								children: [
									showBullets
										? jsxRuntime.jsxs(react.Fragment || "div", {
												children: [
													model.fullSummary &&
														jsxRuntime.jsx("p", {
															className: "mbot-digest-lead",
															children: model.fullSummary,
														}),
													jsxRuntime.jsx("ul", {
														className: "mbot-digest-bullets",
														children: model.bullets.map((b, idx) =>
															jsxRuntime.jsx("li", { children: b }, idx),
														),
													}),
												],
											})
										: markdownNode
											? jsxRuntime.jsx("div", {
													className: "mbot-digest-md",
													children: DigestMarkdownBoundary
														? jsxRuntime.jsx(DigestMarkdownBoundary, {
																text: shownRaw,
																children: markdownNode,
															})
														: markdownNode,
												})
											: jsxRuntime.jsx("pre", {
													className: "mbot-digest-raw",
													children: shownRaw,
												}),
									(needsCut || targetSid || (model.category === "subagent" && sourceThreadId)) &&
										jsxRuntime.jsxs("div", {
											className: "mbot-digest-foot",
											children: [
												needsCut &&
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-tool-action",
														onClick: () => setShowAll(true),
														children: `显示全部（${rawText.length.toLocaleString("en-US")} 字符）`,
													}),
												model.category === "subagent" &&
													sourceThreadId &&
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-tool-action",
														onClick: () => openSubagentRightPanel(ctx, sourceThreadId),
														children: "在右侧查看子任务",
													}),
												targetSid &&
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-tool-action",
														onClick: () => {
															try {
																void ctx.sessions?.open?.(targetSid);
															} catch {
																/* ignore */
															}
														},
														children: "打开原话题",
													}),
											],
										}),
								],
							}),
					],
				});
			}

			ctx.effect(
				() =>
					ctx.slots.inject("conversation.chat.commandview", () =>
						ctx.slots.register({ name: "conversation.chat.commandview", key: "mbot-digest" }, MbotDigestCard),
					),
				"lab-mbot: collapsible digest card view",
			);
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

				const ensureMainDock = () => {
					const mainSid = wsStore.getMainSessionId();
					const existingDock = document.querySelector(".mbot-main-dock");
					if (!mainSid) {
						if (existingDock) existingDock.remove();
						return false;
					}
					const snap = ctx.sessions?.list?.getSnapshot?.();
					const summary = snap?.byId?.[mainSid];
					const regionArea = document.querySelector('[class*="_regionArea"]');
					if (!regionArea || !regionArea.parentNode) return false;
					let dock = existingDock;
					if (!dock || dock.nextElementSibling !== regionArea) {
						dock?.remove?.();
						dock = document.createElement("div");
						dock.className = "mbot-main-dock";
						dock.setAttribute("data-mbot-main-dock", "true");
						const btn = document.createElement("button");
						btn.type = "button";
						btn.className = "mbot-main-btn";
						btn.addEventListener("click", () => {
							const id = wsStore.getMainSessionId();
							if (!id) return;
							try {
								void ctx.sessions?.open?.(id);
							} catch {
								/* ignore */
							}
						});
						const glyph = document.createElement("span");
						glyph.className = "mbot-main-glyph";
						glyph.setAttribute("aria-hidden", "true");
						const titleEl = document.createElement("span");
						titleEl.className = "mbot-main-title";
						const wsEl = document.createElement("span");
						wsEl.className = "mbot-main-ws";
						const timeEl = document.createElement("span");
						timeEl.className = "mbot-main-time";
						btn.appendChild(glyph);
						btn.appendChild(titleEl);
						btn.appendChild(wsEl);
						btn.appendChild(timeEl);
						dock.appendChild(btn);
						regionArea.parentNode.insertBefore(dock, regionArea);
					}
					const btn = dock.querySelector(".mbot-main-btn");
					const glyph = dock.querySelector(".mbot-main-glyph");
					const titleEl = dock.querySelector(".mbot-main-title");
					const wsEl = dock.querySelector(".mbot-main-ws");
					const timeEl = dock.querySelector(".mbot-main-time");
					if (!btn || !glyph || !titleEl || !wsEl || !timeEl) return false;
					const isCurrent = snap?.current === mainSid;
					const label = String(summary?.displayTitle || summary?.title || "主对话").trim() || "主对话";
					const running = Boolean(summary?.running);
					const info = wsStore.get(mainSid);
					if (isCurrent) btn.setAttribute("aria-current", "page");
					else btn.removeAttribute("aria-current");
					btn.setAttribute("aria-label", label);
					btn.setAttribute("title", info?.mode === "remote" && info.login ? `${label} (${info.login})` : label);
					const nextGlyphKey = running ? "run" : "home";
					if (glyph.getAttribute("data-g") !== nextGlyphKey) {
						glyph.setAttribute("data-g", nextGlyphKey);
						glyph.innerHTML = running
							? '<span class="mbot-main-dot"></span>'
							: '<svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M2.6 4.4C2.6 3.5 3.3 2.8 4.2 2.8H11.8C12.7 2.8 13.4 3.5 13.4 4.4V9.8C13.4 10.7 12.7 11.4 11.8 11.4H6.5L3.4 13.6V11.4H4.2C3.3 11.4 2.6 10.7 2.6 9.8V4.4Z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>';
					}
					if (titleEl.textContent !== label) titleEl.textContent = label;
					if (info?.mode === "remote" && info.login) {
						wsEl.style.display = "";
						if (wsEl.textContent !== info.login) wsEl.textContent = info.login;
						if (info.online === false) wsEl.setAttribute("data-offline", "true");
						else wsEl.removeAttribute("data-offline");
					} else {
						wsEl.style.display = "none";
					}
					const rel = formatCompactRelativeTime(summary?.updatedAt);
					if (timeEl.textContent !== rel) timeEl.textContent = rel;
					return true;
				};

				const ensureNewTopicButton = () => {
					const header = document.querySelector('[class*="_sectionHeader"]');
					if (!header) return;
					let btn = header.querySelector(".mbot-new-topic-btn");
					if (!btn) {
						btn = document.createElement("button");
						btn.type = "button";
						btn.className = "mbot-new-topic-btn";
						btn.setAttribute("title", "新开话题");
						btn.setAttribute("aria-label", "新开话题");
						btn.innerHTML =
							'<svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 3.2V12.8M3.2 8H12.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>';
						btn.addEventListener("click", (event) => {
							event.stopPropagation();
							const nativeNew = document.querySelector('[class*="_newSession"]');
							nativeNew?.click?.();
						});
						const searchSlot = header.querySelector('[class*="_searchSlot"]');
						if (searchSlot && searchSlot.parentNode === header) {
							header.insertBefore(btn, searchSlot);
						} else {
							header.appendChild(btn);
						}
					}
				};

				const syncSourceBadges = () => {
					const curSid = String(ctx.sessions?.list?.getSnapshot?.()?.current || "").trim();
					const mainSid = wsStore.getMainSessionId();
					const isMainView = Boolean(curSid && mainSid && curSid === mainSid);
					const nodes = document.querySelectorAll('[data-chat-flow-kind="user"]');
					for (const el of nodes) {
						const timeEl = el.querySelector?.('[class*="_timeStart"]');
						if (!timeEl) continue;
						if (!isMainView) {
							if (timeEl.hasAttribute("data-mbot-src")) timeEl.removeAttribute("data-mbot-src");
							continue;
						}
						const msgId = resolveUserFlowMessageId(el);
						const badge = extractChannelBadgeFromId(msgId);
						if (badge) {
							if (timeEl.getAttribute("data-mbot-src") !== badge) {
								timeEl.setAttribute("data-mbot-src", badge);
							}
						} else if (timeEl.hasAttribute("data-mbot-src")) {
							timeEl.removeAttribute("data-mbot-src");
						}
					}
				};

				const syncRows = () => {
					if (disposed) return;
					const dockMounted = ensureMainDock();
					ensureNewTopicButton();
					const mainSid = wsStore.getMainSessionId();
					const rows = document.querySelectorAll('[class*="_sessionRow"]');
					const titleIndex = rows.length > 0 ? buildTitleIndex() : null;
					for (const row of rows) {
						const sid = resolveSidebarRowSessionId(row, titleIndex);
						const info = sid ? wsStore.get(sid) : null;
						const isMainRow = Boolean(info?.isMain || (mainSid && sid === mainSid));
						if (isMainRow) {
							if (row.getAttribute("data-mbot-main") !== "true") row.setAttribute("data-mbot-main", "true");
							if (dockMounted) {
								if (row.getAttribute("data-mbot-main-dup") !== "true") row.setAttribute("data-mbot-main-dup", "true");
							} else if (row.hasAttribute("data-mbot-main-dup")) {
								row.removeAttribute("data-mbot-main-dup");
							}
						} else {
							if (row.hasAttribute("data-mbot-main")) row.removeAttribute("data-mbot-main");
							if (row.hasAttribute("data-mbot-main-dup")) row.removeAttribute("data-mbot-main-dup");
						}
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
					syncSourceBadges();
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
					document.querySelector(".mbot-main-dock")?.remove?.();
					document.querySelector(".mbot-new-topic-btn")?.remove?.();
				};
			}, "lab-mbot: sidebar session workspace tags");
		}

		/**
		 * 将右侧「工作区文件」顶部路径栏显示替换为当前 Thread 真实工作区（如 `macbook:/Users/alice`、
		 * `gpu:/workspace` 或 `/home/m_principal_...`）。仅写 `data-mbot-root` 属性配合 CSS `::before`，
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
				(candidate.startsWith("~") && !candidate.startsWith("~/")) ||
				URI_SCHEME_RE.test(candidate)
			) {
				return null;
			}
			const normalized = candidate.replace(/\\/g, "/");
			if (normalized.endsWith("/")) return null;
			const segments = normalized.split("/");
			if (segments.some((seg) => seg === "..")) return null;
			if (!normalized.startsWith("/") && !normalized.startsWith("~/")) {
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
			let openPath;
			if (normalized.startsWith("/")) {
				openPath = normalized;
			} else if (normalized.startsWith("~/")) {
				const homeRel = stripDotSlash(normalized.slice(2));
				if (!homeRel) return null;
				openPath = `~/${homeRel}`;
			} else {
				openPath = stripDotSlash(normalized);
			}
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
				const rel = stripDotSlash(norm.replace(/^~\/+/, ""));
				if (!rel) return false;
				const suffix = `/${rel}`;
				return absolutes.filter((abs) => abs.endsWith(suffix)).length !== 1;
			});
		}

		function matchKnownPath(knownPaths, rawCandidate) {
			if (!rawCandidate || knownPaths.length === 0) return undefined;
			if (knownPaths.includes(rawCandidate)) return rawCandidate;
			const normalizedCandidate = rawCandidate.replace(/\\/g, "/");
			const isHomeRel = normalizedCandidate.startsWith("~/");
			const clean = stripDotSlash(isHomeRel ? normalizedCandidate.slice(2) : normalizedCandidate);
			if (!clean) return undefined;
			const exactNorm = knownPaths.filter((item) => stripDotSlash(item.replace(/\\/g, "/").replace(/^~\/+/, "")) === clean);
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
		 * 挑选默认打开的会话：优先唯一置顶「主对话」（`mainSessionId`，缺省时匹配标题「主对话」），
		 * 否则回退到最近活跃的真实会话（排除 subagent、已归档、blank 与 0 轮无标题草稿）。
		 */
		function pickMostRecentRealSession(sessionsSnap, workspacesSnap, mainSessionId = "") {
			if (!sessionsSnap || !Array.isArray(sessionsSnap.ids) || !sessionsSnap.byId) return null;
			const archived = new Set(Array.isArray(workspacesSnap?.archivedSessionIds) ? workspacesSnap.archivedSessionIds : []);
			const preferred = String(mainSessionId || "").trim();
			if (preferred) {
				const s = sessionsSnap.byId[preferred];
				if (s && s.origin !== "subagent" && !archived.has(s.id)) return s.id;
			}
			let titleMain = null;
			let best = null;
			let bestUpdatedAt = Number.NEGATIVE_INFINITY;
			for (const id of sessionsSnap.ids) {
				const s = sessionsSnap.byId[id];
				if (!s || s.origin === "subagent" || archived.has(s.id) || s.blank === true) continue;
				const trimmedTitle = typeof s.title === "string" ? s.title.trim() : "";
				const hasTitle = trimmedTitle.length > 0;
				const proj = s.projectionValues;
				const projBlank = proj?.sessionListMetadata?.blank === true;
				const projZeroTurns = proj?.sessionStats?.turns === 0;
				if (!hasTitle && (projBlank || projZeroTurns)) continue;
				if (trimmedTitle === "主对话" && titleMain === null) titleMain = s.id;
				const ts = Number.isFinite(Number(s.updatedAt)) ? Number(s.updatedAt) : Number.NEGATIVE_INFINITY;
				if (best === null || ts > bestUpdatedAt || (ts === bestUpdatedAt && s.id < best)) {
					best = s.id;
					bestUpdatedAt = ts;
				}
			}
			return titleMain || best;
		}

		/**
		 * 个人助手默认落点：打开 `/` 且未指定 `/session-...` 时，永远优先进入唯一「主对话」
		 * （无主对话时回退最近活跃真实会话），不再自动新建空白 `ubuntu` 草稿；
		 * 只有用户显式点击「＋」新开话题（经 `openWorkspace`）或完全没有历史会话时才新建草稿。
		 */
		function installDefaultSessionNavigation(ctx, wsStore) {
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
							if (wsStore?.ready) {
								await Promise.race([
									wsStore.ready,
									new Promise((resolve) => setTimeout(resolve, 1_200)),
								]);
							}
							const sessionsSnap = this?.sessions?.list?.getSnapshot?.() ?? ctx.sessions?.list?.getSnapshot?.();
							const workspacesSnap = this?.workspaces?.list?.getSnapshot?.();
							const mainId = wsStore?.getMainSessionId?.() || "";
							const targetId = pickMostRecentRealSession(sessionsSnap, workspacesSnap, mainId);
							if (targetId) return targetId;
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
			workspace: {
				zh: {
					"section.sessions": "话题",
				},
				en: {
					"section.sessions": "Topics",
				},
			},
			sidebar: {
				zh: {
					"session.new": "新话题",
				},
				en: {
					"session.new": "New topic",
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

		/**
		 * 给 lab-mbot 注入的 context 通知行打上 `data-mbot-notice="1"`，供 BRAND_CSS 去掉小圆点和
		 * 「lab-mbot」插件名标签。`data-context-source` 的属性值恒为 "true"（插件名是文字），
		 * CSS 选不到，所以用 observer 标一个属性。
		 */
		function installContextNoticeTagging(ctx) {
			if (typeof document === "undefined" || typeof MutationObserver !== "function") return;
			const tag = () => {
				let rows;
				try {
					rows = document.querySelectorAll("[data-disclosure-row]:not([data-mbot-notice])");
				} catch {
					return;
				}
				for (const row of rows) {
					let src = null;
					for (const child of row.children) {
						if (child.getAttribute && child.getAttribute("data-context-source") !== null) {
							src = child;
							break;
						}
					}
					if (src && (src.textContent || "").trim() === "lab-mbot") row.setAttribute("data-mbot-notice", "1");
				}
			};
			tag();
			let queued = false;
			const observer = new MutationObserver(() => {
				if (queued) return;
				queued = true;
				requestAnimationFrame(() => {
					queued = false;
					tag();
				});
			});
			observer.observe(document.body, { childList: true, subtree: true });
			ctx.effect(() => () => observer.disconnect(), "lab-mbot: tag context notices");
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

		const OFFICE_PREVIEW_ID = "@lab/dsh-agent-mbot/office";
		const OFFICE_PREVIEW_EXTENSIONS = ["pptx", "docx", "xlsx", "xls", "ods", "xlsb"];
		const BINARY_PREVIEW_ID = "@lab/dsh-agent-mbot/binary";
		const BINARY_PREVIEW_EXTENSIONS = [
			"ppt", "doc",
			"key", "pages", "numbers",
			"zip", "tar", "gz", "tgz", "7z", "rar",
			"dmg", "pkg", "epub", "whl", "bin",
		];
		const FILE_ADDRESS_PREFIX = "dsh-resource://file/";

		function classifyOfficeExtension(fileName) {
			const clean = String(fileName || "").trim();
			const dot = clean.lastIndexOf(".");
			if (dot <= 0 || dot >= clean.length - 1) return "";
			const ext = clean.slice(dot + 1).toLowerCase();
			if (ext === "pptx") return "pptx";
			if (ext === "docx") return "docx";
			if (ext === "xlsx" || ext === "xls" || ext === "ods" || ext === "xlsb") return "xlsx";
			return "";
		}

		function excelColumnLabel(index) {
			let n = Number(index);
			if (!Number.isFinite(n) || n < 0) return "";
			let out = "";
			while (n >= 0) {
				out = String.fromCharCode((n % 26) + 65) + out;
				n = Math.floor(n / 26) - 1;
			}
			return out;
		}

		function decodeExcelCellRef(ref) {
			const m = /^([A-Z]+)(\d+)$/i.exec(String(ref || "").trim());
			if (!m) return null;
			const letters = m[1].toUpperCase();
			let c = 0;
			for (let i = 0; i < letters.length; i += 1) {
				c = c * 26 + (letters.charCodeAt(i) - 64);
			}
			return { c: c - 1, r: Math.max(0, Number(m[2]) - 1) };
		}

		function decodeExcelRange(ref) {
			const parts = String(ref || "").split(":");
			const s = decodeExcelCellRef(parts[0]);
			if (!s) return null;
			const e = parts.length > 1 ? decodeExcelCellRef(parts[1]) : s;
			if (!e) return { s, e: s };
			return {
				s: { r: Math.min(s.r, e.r), c: Math.min(s.c, e.c) },
				e: { r: Math.max(s.r, e.r), c: Math.max(s.c, e.c) },
			};
		}

		function formatSheetCellValue(cell) {
			if (!cell || typeof cell !== "object") return "";
			if (typeof cell.w === "string") return cell.w;
			if (
				(cell.v instanceof Date || Object.prototype.toString.call(cell.v) === "[object Date]") &&
				!Number.isNaN(cell.v.getTime())
			) {
				const d = cell.v;
				const y = d.getFullYear();
				const mo = String(d.getMonth() + 1).padStart(2, "0");
				const da = String(d.getDate()).padStart(2, "0");
				const hh = d.getHours();
				const mm = d.getMinutes();
				const ss = d.getSeconds();
				if (hh === 0 && mm === 0 && ss === 0) return `${y}-${mo}-${da}`;
				return `${y}-${mo}-${da} ${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
			}
			if (cell.v === null || cell.v === undefined) return "";
			return String(cell.v);
		}

		/** 将 SheetJS 工作表转为安全、支持合并单元格与分页截断的纯数据网格（零 innerHTML）。 */
		function buildXlsxSheetGrid(worksheet, { maxRows = 500, maxCols = 100 } = {}) {
			if (!worksheet || typeof worksheet !== "object" || !worksheet["!ref"]) {
				return {
					columns: [],
					rows: [],
					totalRows: 0,
					totalCols: 0,
					renderedRows: 0,
					renderedCols: 0,
					truncatedRows: false,
					truncatedCols: false,
				};
			}
			const range = decodeExcelRange(worksheet["!ref"]);
			if (!range) {
				return {
					columns: [],
					rows: [],
					totalRows: 0,
					totalCols: 0,
					renderedRows: 0,
					renderedCols: 0,
					truncatedRows: false,
					truncatedCols: false,
				};
			}
			const totalRows = Math.max(0, range.e.r - range.s.r + 1);
			const totalCols = Math.max(0, range.e.c - range.s.c + 1);
			const renderedRows = Math.min(totalRows, Math.max(1, Number(maxRows) || 500));
			const renderedCols = Math.min(totalCols, Math.max(1, Number(maxCols) || 100));
			const endR = range.s.r + renderedRows - 1;
			const endC = range.s.c + renderedCols - 1;

			const mergeSpans = new Map();
			const mergeCovered = new Set();
			const merges = Array.isArray(worksheet["!merges"]) ? worksheet["!merges"] : [];
			for (const m of merges) {
				if (!m?.s || !m?.e) continue;
				const sr = Math.max(range.s.r, Number(m.s.r));
				const sc = Math.max(range.s.c, Number(m.s.c));
				const er = Math.min(endR, Number(m.e.r));
				const ec = Math.min(endC, Number(m.e.c));
				if (sr > endR || sc > endC || er < sr || ec < sc) continue;
				const rowSpan = er - sr + 1;
				const colSpan = ec - sc + 1;
				if (rowSpan === 1 && colSpan === 1) continue;
				mergeSpans.set(`${sr},${sc}`, { rowSpan, colSpan });
				for (let r = sr; r <= er; r += 1) {
					for (let c = sc; c <= ec; c += 1) {
						if (r === sr && c === sc) continue;
						mergeCovered.add(`${r},${c}`);
					}
				}
			}

			const columns = [];
			for (let c = range.s.c; c <= endC; c += 1) {
				columns.push({ index: c, label: excelColumnLabel(c) });
			}

			const rows = [];
			for (let r = range.s.r; r <= endR; r += 1) {
				const cells = [];
				for (let c = range.s.c; c <= endC; c += 1) {
					const key = `${r},${c}`;
					if (mergeCovered.has(key)) continue;
					const addr = `${excelColumnLabel(c)}${r + 1}`;
					const span = mergeSpans.get(key);
					cells.push({
						key,
						text: formatSheetCellValue(worksheet[addr]),
						rowSpan: span ? span.rowSpan : 1,
						colSpan: span ? span.colSpan : 1,
					});
				}
				rows.push({ rowNumber: r + 1, cells });
			}

			return {
				columns,
				rows,
				totalRows,
				totalCols,
				renderedRows,
				renderedCols,
				truncatedRows: totalRows > renderedRows,
				truncatedCols: totalCols > renderedCols,
			};
		}

		const OFFICE_VENDOR_SCRIPT_CACHE = new Map();
		function loadOfficeVendorScript(fileName) {
			const clean = String(fileName || "").trim();
			if (!clean) return Promise.reject(new Error("缺少预览组件文件名"));
			const cached = OFFICE_VENDOR_SCRIPT_CACHE.get(clean);
			if (cached) return cached;
			const promise = new Promise((resolve, reject) => {
				if (typeof document === "undefined" || !document.head) {
					reject(new Error("当前环境不支持加载浏览器预览脚本"));
					return;
				}
				const script = document.createElement("script");
				script.src = `/mbot-auth/office-vendor/${encodeURIComponent(clean)}?v=1`;
				script.async = true;
				script.onload = () => resolve();
				script.onerror = () => {
					OFFICE_VENDOR_SCRIPT_CACHE.delete(clean);
					try {
						script.remove();
					} catch {
						/* ignore */
					}
					reject(new Error(`加载前端预览组件 ${clean} 失败`));
				};
				document.head.appendChild(script);
			});
			OFFICE_VENDOR_SCRIPT_CACHE.set(clean, promise);
			return promise;
		}

		function uint8ToArrayBuffer(bytes) {
			if (!bytes) return null;
			if (bytes instanceof ArrayBuffer) return bytes.slice(0);
			if (ArrayBuffer.isView(bytes)) {
				return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
			}
			return null;
		}

		function triggerOfficeFileDownload(data, parsed, fileName) {
			if (data && typeof Blob !== "undefined" && typeof URL !== "undefined") {
				try {
					const blob = new Blob([data], { type: "application/octet-stream" });
					const blobUrl = URL.createObjectURL(blob);
					const a = document.createElement("a");
					a.href = blobUrl;
					a.download = fileName;
					document.body.appendChild(a);
					a.click();
					a.remove();
					setTimeout(() => URL.revokeObjectURL(blobUrl), 5_000);
					return;
				} catch {
					/* fall back to server route */
				}
			}
			const dlUrl = buildFileDownloadUrl(parsed?.sessionId || "", parsed?.path || "");
			if (dlUrl) window.location.assign(dlUrl);
		}

		function paintPptxSlides(previewer, pptx, { renderWidth, mode, currentSlide }) {
			if (!previewer || !pptx || !previewer.wrapper || !previewer.htmlRender) return;
			const total = Array.isArray(pptx.slides) ? pptx.slides.length : 0;
			try {
				previewer.destroy();
			} catch {
				/* ignore */
			}
			previewer.wrapper.innerHTML = "";
			previewer.wrapper.style.setProperty("width", `${renderWidth}px`);
			previewer.wrapper.style.setProperty("background", "transparent");
			const baseW = Number(pptx.width) || 960;
			const baseH = Number(pptx.height) || 540;
			previewer.htmlRender.options.viewPort = {
				width: renderWidth,
				height: Math.round((renderWidth * baseH) / baseW),
			};
			if (typeof previewer.htmlRender._calcScaleAndRenderPort === "function") {
				previewer.htmlRender._calcScaleAndRenderPort();
			}
			if (total === 0) return;
			if (mode === "slide") {
				const idx = Math.max(0, Math.min(total - 1, Number(currentSlide) || 0));
				previewer.currentIndex = idx;
				previewer.htmlRender.renderSlide(idx);
				return;
			}
			for (let i = 0; i < total; i += 1) {
				const cap = document.createElement("div");
				cap.className = "mbot-pptx-caption";
				cap.textContent = `第 ${i + 1} / ${total} 页`;
				previewer.wrapper.append(cap);
				previewer.htmlRender.renderSlide(i);
			}
		}

		function parseSessionFileAddress(address) {
			if (typeof address !== "string" || !address.startsWith(FILE_ADDRESS_PREFIX)) return null;
			try {
				const end = address.search(/[?#]/);
				const [scope, ...rest] = address.slice(FILE_ADDRESS_PREFIX.length, end === -1 ? undefined : end).split("/");
				if (scope === "session") {
					const [id, ...segments] = rest;
					if (!id || segments.length === 0) return null;
					return {
						sessionId: decodeURIComponent(id),
						path: segments.map(decodeURIComponent).join("/"),
					};
				}
			} catch {
				return null;
			}
			return null;
		}

		function formatByteSize(bytes) {
			const n = Number(bytes);
			if (!Number.isFinite(n) || n < 0) return "";
			if (n < 1024) return `${n} B`;
			if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
			return `${(n / (1024 * 1024)).toFixed(2)} MB`;
		}

		function buildFileDownloadUrl(sessionId, filePath) {
			const sid = String(sessionId || "").trim();
			const p = String(filePath || "").trim();
			if (!sid || !p) return "";
			const qs = new URLSearchParams({ sessionId: sid, path: p });
			return `/mbot-auth/file-download?${qs.toString()}`;
		}

		/** 注册纯前端 Office 预览器（PPTX / DOCX / XLSX / XLS / ODS / XLSB），浏览器内按需懒加载解析渲染。 */
		function installOfficeDocumentPreview(ctx) {
			function DownloadIcon() {
				return jsxRuntime.jsx("svg", {
					width: 13,
					height: 13,
					viewBox: "0 0 16 16",
					fill: "none",
					"aria-hidden": true,
					children: jsxRuntime.jsx("path", {
						d: "M8 2.5V10.2M8 10.2L5 7.3M8 10.2L11 7.3M3 12.8H13",
						stroke: "currentColor",
						strokeWidth: 1.4,
						strokeLinecap: "round",
						strokeLinejoin: "round",
					}),
				});
			}

			function OfficeDocumentBody({ resourceAddress, content }) {
				const parsed = react.useMemo(() => parseSessionFileAddress(resourceAddress), [resourceAddress]);
				const filePath = parsed?.path || "";
				const fileName = mentionBasename(filePath) || "文档";
				const dot = fileName.lastIndexOf(".");
				const ext = dot > 0 && dot < fileName.length - 1 ? fileName.slice(dot + 1).toUpperCase() : "OFFICE";
				const kind = classifyOfficeExtension(fileName);
				const data = content?.kind === "bytes" ? content.data : undefined;
				const sizeText = data ? formatByteSize(data.byteLength ?? data.length ?? 0) : "";

				const [status, setStatus] = react.useState("loading");
				const [errorMsg, setErrorMsg] = react.useState("");
				const [retryTick, setRetryTick] = react.useState(0);

				/* PPTX / DOCX 视图控制状态 */
				const [pptxMode, setPptxMode] = react.useState("list");
				const [pptxSlide, setPptxSlide] = react.useState(0);
				const [pptxTotal, setPptxTotal] = react.useState(0);
				const [zoom, setZoom] = react.useState(1);
				const [paneWidth, setPaneWidth] = react.useState(0);

				/* DOCX 缩放测量结果 */
				const [docxDims, setDocxDims] = react.useState({ w: 0, h: 0 });

				/* XLSX 工作簿与当前工作表分页状态 */
				const [xlsxState, setXlsxState] = react.useState(null);
				const [activeSheet, setActiveSheet] = react.useState(0);
				const [rowCap, setRowCap] = react.useState(500);

				const stageRef = react.useRef(null);
				const pptxMountRef = react.useRef(null);
				const pptxInstRef = react.useRef(null);
				const docxBodyRef = react.useRef(null);
				const docxStyleRef = react.useRef(null);

				const onDownload = () => triggerOfficeFileDownload(data, parsed, fileName);
				const stepZoom = (delta) =>
					setZoom((z) => {
						const next = Math.round((z + delta) * 100) / 100;
						return Math.max(0.5, Math.min(2.0, next));
					});

				/* 监听容器宽度变化（拖拽侧栏 / 切换全屏），自动适配 PPTX 和 DOCX 宽度。 */
				useEffectSafe(() => {
					const el = stageRef.current;
					if (!el) return undefined;
					const readWidth = () => {
						const w = Math.floor(el.clientWidth || 0);
						if (w > 0) {
							setPaneWidth((prev) => (Math.abs(prev - w) >= 12 ? w : prev));
						}
					};
					readWidth();
					if (typeof ResizeObserver !== "function") return undefined;
					let timer = null;
					const ro = new ResizeObserver(() => {
						if (timer) clearTimeout(timer);
						timer = setTimeout(readWidth, 120);
					});
					ro.observe(el);
					return () => {
						if (timer) clearTimeout(timer);
						ro.disconnect();
					};
				}, [kind]);

				/* 键盘左右键在 PPTX 单页模式下翻页。 */
				useEffectSafe(() => {
					if (kind !== "pptx" || pptxMode !== "slide" || pptxTotal <= 1) return undefined;
					const onKeyDown = (e) => {
						const tag = String(e.target?.tagName || "").toLowerCase();
						if (tag === "input" || tag === "textarea" || e.target?.isContentEditable) return;
						if (e.key === "ArrowLeft") {
							setPptxSlide((i) => Math.max(0, i - 1));
						} else if (e.key === "ArrowRight") {
							setPptxSlide((i) => Math.min(pptxTotal - 1, i + 1));
						}
					};
					document.addEventListener("keydown", onKeyDown);
					return () => document.removeEventListener("keydown", onKeyDown);
				}, [kind, pptxMode, pptxTotal]);

				/* 加载并解析当前文件内容（按格式懒加载对应前端库）。 */
				useEffectSafe(() => {
					let cancelled = false;
					if (!data) {
						setStatus("loading");
						setErrorMsg("");
						return undefined;
					}
					if (!kind) {
						setStatus("error");
						setErrorMsg(`暂不支持在侧边栏直接渲染 ${ext} 文件`);
						return undefined;
					}
					setStatus("loading");
					setErrorMsg("");
					setPptxSlide(0);
					setPptxTotal(0);
					setZoom(1);
					setDocxDims({ w: 0, h: 0 });
					setActiveSheet(0);
					setRowCap(500);
					setXlsxState(null);

					const cleanupDom = () => {
						const inst = pptxInstRef.current;
						if (inst?.previewer) {
							try {
								inst.previewer.destroy();
							} catch {
								/* ignore */
							}
						}
						pptxInstRef.current = null;
						if (pptxMountRef.current) pptxMountRef.current.innerHTML = "";
						if (docxBodyRef.current) docxBodyRef.current.innerHTML = "";
						if (docxStyleRef.current) docxStyleRef.current.innerHTML = "";
					};

					(async () => {
						try {
							if (kind === "pptx") {
								await loadOfficeVendorScript("pptx-preview.umd.js");
								if (cancelled) return;
								const initFn = window.pptxPreview?.init;
								if (typeof initFn !== "function") {
									throw new Error("PPTX 渲染引擎初始化失败");
								}
								const mount = pptxMountRef.current;
								if (!mount) throw new Error("PPTX 渲染容器未就绪");
								cleanupDom();
								const ab = uint8ToArrayBuffer(data);
								if (!ab) throw new Error("文件字节为空");
								const availW = Math.max(280, (stageRef.current?.clientWidth || paneWidth || 620) - 32);
								const renderW = Math.max(240, Math.round(availW * zoom));
								const previewer = initFn(mount, { width: renderW, mode: "list" });
								const pptx = await previewer.load(ab);
								if (cancelled) {
									try {
										previewer.destroy();
									} catch {
										/* ignore */
									}
									return;
								}
								const total = Array.isArray(pptx?.slides) ? pptx.slides.length : 0;
								pptxInstRef.current = { previewer, pptx };
								setPptxTotal(total);
								paintPptxSlides(previewer, pptx, {
									renderWidth: renderW,
									mode: pptxMode,
									currentSlide: 0,
								});
								setStatus("ready");
								return;
							}

							if (kind === "docx") {
								await loadOfficeVendorScript("jszip.min.js");
								await loadOfficeVendorScript("docx-preview.min.js");
								if (cancelled) return;
								const renderAsync = window.docx?.renderAsync;
								if (typeof renderAsync !== "function") {
									throw new Error("DOCX 渲染引擎初始化失败");
								}
								const bodyEl = docxBodyRef.current;
								const styleEl = docxStyleRef.current;
								if (!bodyEl || !styleEl) throw new Error("DOCX 渲染容器未就绪");
								bodyEl.innerHTML = "";
								styleEl.innerHTML = "";
								const ab = uint8ToArrayBuffer(data);
								if (!ab) throw new Error("文件字节为空");
								await renderAsync(ab, bodyEl, styleEl, {
									className: "mbot-docx",
									inWrapper: true,
									ignoreWidth: false,
									ignoreHeight: false,
									ignoreFonts: false,
									breakPages: true,
									ignoreLastRenderedPageBreak: true,
									useBase64URL: true,
									renderHeaders: true,
									renderFooters: true,
									renderFootnotes: true,
									renderEndnotes: true,
								});
								if (cancelled) return;
								setStatus("ready");
								requestAnimationFrame(() => {
									if (cancelled || !docxBodyRef.current) return;
									const sec = docxBodyRef.current.querySelector("section.mbot-docx");
									const w = Math.max(sec?.offsetWidth || 0, docxBodyRef.current.scrollWidth || 0);
									const h = Math.max(docxBodyRef.current.scrollHeight || 0, docxBodyRef.current.offsetHeight || 0);
									if (w > 0 && h > 0) setDocxDims({ w, h });
								});
								return;
							}

							if (kind === "xlsx") {
								await loadOfficeVendorScript("xlsx.full.min.js");
								if (cancelled) return;
								const xlsxLib = window.XLSX;
								if (typeof xlsxLib?.read !== "function") {
									throw new Error("表格解析引擎初始化失败");
								}
								const wb = xlsxLib.read(data, { type: "array", cellDates: true, cellNF: true });
								if (cancelled) return;
								const names = Array.isArray(wb?.SheetNames) ? wb.SheetNames : [];
								setXlsxState({ workbook: wb, sheetNames: names });
								setStatus("ready");
							}
						} catch (err) {
							if (cancelled) return;
							setErrorMsg(String(err?.message || err || "文档解析失败"));
							setStatus("error");
						}
					})();

					return () => {
						cancelled = true;
						cleanupDom();
					};
				}, [kind, data, retryTick]);

				/* PPTX 切换模式 / 翻页 / 缩放 / 面板宽度变化时直接重绘，零重复解压。 */
				useEffectSafe(() => {
					if (kind !== "pptx" || status !== "ready") return;
					const inst = pptxInstRef.current;
					if (!inst?.previewer || !inst?.pptx) return;
					const availW = Math.max(280, (stageRef.current?.clientWidth || paneWidth || 620) - 32);
					const renderW = Math.max(240, Math.round(availW * zoom));
					paintPptxSlides(inst.previewer, inst.pptx, {
						renderWidth: renderW,
						mode: pptxMode,
						currentSlide: pptxSlide,
					});
				}, [kind, status, pptxMode, pptxSlide, zoom, paneWidth]);

				/* DOCX 面板尺寸变化时重新读取文档固有尺寸。 */
				useEffectSafe(() => {
					if (kind !== "docx" || status !== "ready" || !docxBodyRef.current) return;
					const sec = docxBodyRef.current.querySelector("section.mbot-docx");
					const w = Math.max(sec?.offsetWidth || 0, docxBodyRef.current.scrollWidth || 0);
					const h = Math.max(docxBodyRef.current.scrollHeight || 0, docxBodyRef.current.offsetHeight || 0);
					if (w > 0 && h > 0) setDocxDims({ w, h });
				}, [kind, status, paneWidth]);

				const activeSheetName = xlsxState?.sheetNames?.[activeSheet] || "";
				const sheetGrid = react.useMemo(() => {
					if (kind !== "xlsx" || !xlsxState?.workbook || !activeSheetName) return null;
					return buildXlsxSheetGrid(xlsxState.workbook.Sheets?.[activeSheetName], {
						maxRows: rowCap,
						maxCols: 100,
					});
				}, [kind, xlsxState, activeSheetName, rowCap]);

				const docxAvailW = Math.max(260, (paneWidth || 620) - 24);
				const docxFitScale = docxDims.w > docxAvailW ? docxAvailW / docxDims.w : 1;
				const docxScale = Math.max(0.35, Math.min(2.0, docxFitScale * zoom));
				const zoomLabel = Math.abs(zoom - 1) < 0.01 ? "适应" : `${Math.round(zoom * 100)}%`;

				const metaParts = [sizeText];
				if (kind === "pptx" && pptxTotal > 0) {
					metaParts.push(`共 ${pptxTotal} 页`);
				} else if (kind === "xlsx" && xlsxState?.sheetNames?.length) {
					metaParts.push(`${xlsxState.sheetNames.length} 个工作表`);
					if (sheetGrid) metaParts.push(`${sheetGrid.totalRows} 行 × ${sheetGrid.totalCols} 列`);
				}

				const renderErrorCard = () =>
					jsxRuntime.jsx("div", {
						className: "mbot-binary-wrap",
						children: jsxRuntime.jsxs("div", {
							className: "mbot-binary-card",
							children: [
								jsxRuntime.jsx("span", { className: "mbot-binary-badge", children: ext }),
								jsxRuntime.jsx("div", { className: "mbot-binary-name", children: fileName }),
								jsxRuntime.jsx("p", {
									className: "mbot-binary-hint",
									children: `前端渲染遇到问题：${errorMsg || "文件格式不支持或已加密"}。你可以重试或直接下载到本地查看。`,
								}),
								jsxRuntime.jsxs("div", {
									style: { display: "inline-flex", gap: "8px", flexWrap: "wrap", justifyContent: "center" },
									children: [
										jsxRuntime.jsx("button", {
											type: "button",
											className: "mbot-office-btn",
											style: { height: "34px", padding: "0 14px", fontSize: "13px" },
											onClick: () => setRetryTick((n) => n + 1),
											children: "重试",
										}),
										jsxRuntime.jsxs("button", {
											type: "button",
											className: "mbot-binary-btn",
											onClick: onDownload,
											children: [jsxRuntime.jsx(DownloadIcon, {}), jsxRuntime.jsx("span", { children: "下载到本地" })],
										}),
									],
								}),
							],
						}),
					});

				return jsxRuntime.jsxs("div", {
					className: "mbot-office-root",
					"data-mbot-office-preview": kind || "unknown",
					children: [
						jsxRuntime.jsxs("div", {
							className: "mbot-office-bar",
							children: [
								jsxRuntime.jsxs("div", {
									className: "mbot-office-bar-left",
									children: [
										jsxRuntime.jsx("span", {
											className: `mbot-office-pill mbot-office-pill--${kind || "pptx"}`,
											children: ext,
										}),
										jsxRuntime.jsx("span", {
											className: "mbot-office-meta",
											children: metaParts.filter(Boolean).join(" / "),
										}),
									],
								}),
								jsxRuntime.jsxs("div", {
									className: "mbot-office-bar-right",
									children: [
										kind === "pptx" &&
											pptxTotal > 0 &&
											jsxRuntime.jsxs("div", {
												className: "mbot-office-seg",
												children: [
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-seg-btn",
														"data-active": pptxMode === "list" ? "true" : "false",
														onClick: () => setPptxMode("list"),
														children: "连续",
													}),
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-seg-btn",
														"data-active": pptxMode === "slide" ? "true" : "false",
														onClick: () => setPptxMode("slide"),
														children: "单页",
													}),
												],
											}),
										kind === "pptx" &&
											pptxMode === "slide" &&
											pptxTotal > 0 &&
											jsxRuntime.jsxs(react.Fragment, {
												children: [
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-btn",
														disabled: pptxSlide <= 0,
														onClick: () => setPptxSlide((i) => Math.max(0, i - 1)),
														children: "上一页",
													}),
													jsxRuntime.jsx("span", {
														className: "mbot-office-page-num",
														children: `${pptxSlide + 1} / ${pptxTotal}`,
													}),
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-btn",
														disabled: pptxSlide >= pptxTotal - 1,
														onClick: () => setPptxSlide((i) => Math.min(pptxTotal - 1, i + 1)),
														children: "下一页",
													}),
												],
											}),
										(kind === "pptx" || kind === "docx") &&
											status === "ready" &&
											jsxRuntime.jsxs(react.Fragment, {
												children: [
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-btn",
														title: "缩小",
														onClick: () => stepZoom(-0.15),
														children: "−",
													}),
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-btn",
														title: "重置为适应宽度",
														onClick: () => setZoom(1),
														children: zoomLabel,
													}),
													jsxRuntime.jsx("button", {
														type: "button",
														className: "mbot-office-btn",
														title: "放大",
														onClick: () => stepZoom(0.15),
														children: "+",
													}),
												],
											}),
										jsxRuntime.jsxs("button", {
											type: "button",
											className: "mbot-office-btn mbot-office-btn--primary",
											onClick: onDownload,
											children: [jsxRuntime.jsx(DownloadIcon, {}), jsxRuntime.jsx("span", { children: "下载" })],
										}),
									],
								}),
							],
						}),
						kind === "xlsx" &&
							status === "ready" &&
							xlsxState?.sheetNames?.length > 1 &&
							jsxRuntime.jsx("div", {
								className: "mbot-xlsx-tabs",
								children: xlsxState.sheetNames.map((sheetName, idx) =>
									jsxRuntime.jsx(
										"button",
										{
											type: "button",
											className: "mbot-xlsx-tab",
											"data-active": idx === activeSheet ? "true" : "false",
											onClick: () => {
												setActiveSheet(idx);
												setRowCap(500);
											},
											children: sheetName,
										},
										`${idx}:${sheetName}`,
									),
								),
							}),
						jsxRuntime.jsxs("div", {
							ref: stageRef,
							className: `mbot-office-stage mbot-office-stage--${kind || "pptx"}`,
							children: [
								status === "error" && renderErrorCard(),
								status === "loading" &&
									jsxRuntime.jsxs("div", {
										className: "mbot-office-state",
										children: [
											jsxRuntime.jsx("div", { className: "mbot-office-spinner" }),
											jsxRuntime.jsx("span", {
												children: data ? `正在浏览器内渲染 ${ext} 文档…` : "正在读取文件内容…",
											}),
										],
									}),
								kind === "pptx" &&
									jsxRuntime.jsx("div", {
										ref: pptxMountRef,
										style: { visibility: status === "ready" ? "visible" : "hidden" },
									}),
								kind === "docx" &&
									jsxRuntime.jsxs("div", {
										className: "mbot-docx-outer",
										style:
											docxDims.w > 0 && docxDims.h > 0
												? {
														width: `${Math.round(docxDims.w * docxScale)}px`,
														height: `${Math.round(docxDims.h * docxScale)}px`,
														overflow: "hidden",
														visibility: status === "ready" ? "visible" : "hidden",
													}
												: { visibility: status === "ready" ? "visible" : "hidden" },
										children: [
											jsxRuntime.jsx("div", { ref: docxStyleRef }),
											jsxRuntime.jsx("div", {
												ref: docxBodyRef,
												className: "mbot-docx-inner",
												style:
													docxDims.w > 0
														? {
																width: `${docxDims.w}px`,
																transform: `scale(${docxScale})`,
															}
														: undefined,
											}),
										],
									}),
								kind === "xlsx" &&
									status === "ready" &&
									sheetGrid &&
									(sheetGrid.rows.length === 0
										? jsxRuntime.jsx("div", {
												className: "mbot-office-state",
												children: "当前工作表为空",
											})
										: jsxRuntime.jsxs(react.Fragment, {
												children: [
													jsxRuntime.jsxs("table", {
														className: "mbot-xlsx-table",
														children: [
															jsxRuntime.jsx("thead", {
																children: jsxRuntime.jsxs("tr", {
																	children: [
																		jsxRuntime.jsx("th", { className: "mbot-xlsx-corner", children: "" }),
																		sheetGrid.columns.map((col) =>
																			jsxRuntime.jsx("th", { children: col.label }, col.index),
																		),
																	],
																}),
															}),
															jsxRuntime.jsx("tbody", {
																children: sheetGrid.rows.map((row) =>
																	jsxRuntime.jsxs(
																		"tr",
																		{
																			children: [
																				jsxRuntime.jsx("th", {
																					className: "mbot-xlsx-rownum",
																					children: row.rowNumber,
																				}),
																				row.cells.map((cell) =>
																					jsxRuntime.jsx(
																						"td",
																						{
																							rowSpan: cell.rowSpan > 1 ? cell.rowSpan : undefined,
																							colSpan: cell.colSpan > 1 ? cell.colSpan : undefined,
																							children: cell.text,
																						},
																						cell.key,
																					),
																				),
																			],
																		},
																		row.rowNumber,
																	),
																),
															}),
														],
													}),
													(sheetGrid.truncatedRows || sheetGrid.truncatedCols) &&
														jsxRuntime.jsxs("div", {
															className: "mbot-xlsx-more",
															children: [
																jsxRuntime.jsx("span", {
																	children: `当前显示 ${sheetGrid.renderedRows} / ${sheetGrid.totalRows} 行${sheetGrid.truncatedCols ? `（列已截断至前 ${sheetGrid.renderedCols} 列）` : ""}`,
																}),
																sheetGrid.truncatedRows &&
																	jsxRuntime.jsx("button", {
																		type: "button",
																		className: "mbot-office-btn",
																		onClick: () => setRowCap((n) => n + 500),
																		children: "加载更多 (+500 行)",
																	}),
															],
														}),
												],
											})),
							],
						}),
					],
				});
			}

			ctx.inject(["documentPreviews"], (inner) => {
				try {
					const previews = inner.get("documentPreviews");
					if (!previews || typeof previews.register !== "function") return;
					inner.effect(
						() =>
							previews.register({
								id: OFFICE_PREVIEW_ID,
								extensions: OFFICE_PREVIEW_EXTENSIONS,
								priority: "external",
								title: () => "文档预览",
								loading: "bytes-complete",
								wrap: false,
							}),
						"lab-mbot: office document preview metadata",
					);
				} catch {
					/* ignore */
				}
			});
			ctx.effect(
				() =>
					ctx.slots.inject("sidebar.right.tab.document", () =>
						ctx.slots.register(
							{
								name: "sidebar.right.tab.document",
								key: OFFICE_PREVIEW_ID,
							},
							OfficeDocumentBody,
						),
					),
				"lab-mbot: office document preview body",
			);
		}

		/** 注册压缩包与旧版二进制文件的右侧边栏信息与下载视图，替代「是二进制文件」报错。 */
		function installBinaryDocumentPreview(ctx) {
			function BinaryFileBody({ resourceAddress, content }) {
				const parsed = react.useMemo(() => parseSessionFileAddress(resourceAddress), [resourceAddress]);
				const filePath = parsed?.path || "";
				const fileName = mentionBasename(filePath) || "文件";
				const dot = fileName.lastIndexOf(".");
				const ext = dot > 0 && dot < fileName.length - 1 ? fileName.slice(dot + 1).toUpperCase() : "FILE";
				const data = content?.kind === "bytes" ? content.data : undefined;
				const sizeText = data ? formatByteSize(data.byteLength ?? data.length ?? 0) : "";

				const onDownload = () => triggerOfficeFileDownload(data, parsed, fileName);

				return jsxRuntime.jsx("div", {
					className: "mbot-binary-wrap",
					"data-mbot-binary-preview": true,
					children: jsxRuntime.jsxs("div", {
						className: "mbot-binary-card",
						children: [
							jsxRuntime.jsx("span", { className: "mbot-binary-badge", children: ext }),
							jsxRuntime.jsx("div", { className: "mbot-binary-name", children: fileName }),
							(sizeText || filePath) &&
								jsxRuntime.jsx("div", {
									className: "mbot-binary-meta",
									children: [sizeText, filePath].filter(Boolean).join(" / "),
								}),
							jsxRuntime.jsx("p", {
								className: "mbot-binary-hint",
								children: `浏览器侧边栏暂不支持直接渲染 ${ext} 文件，请下载到本地打开查看。`,
							}),
							jsxRuntime.jsxs("button", {
								type: "button",
								className: "mbot-binary-btn",
								onClick: onDownload,
								children: [
									jsxRuntime.jsx("svg", {
										width: 14, height: 14, viewBox: "0 0 16 16", fill: "none", "aria-hidden": true,
										children: jsxRuntime.jsx("path", {
											d: "M8 2.5V10.2M8 10.2L5 7.3M8 10.2L11 7.3M3 12.8H13",
											stroke: "currentColor", strokeWidth: 1.4, strokeLinecap: "round", strokeLinejoin: "round",
										}),
									}),
									jsxRuntime.jsx("span", { children: "下载到本地" }),
								],
							}),
						],
					}),
				});
			}

			ctx.inject(["documentPreviews"], (inner) => {
				try {
					const previews = inner.get("documentPreviews");
					if (!previews || typeof previews.register !== "function") return;
					inner.effect(
						() =>
							previews.register({
								id: BINARY_PREVIEW_ID,
								extensions: BINARY_PREVIEW_EXTENSIONS,
								priority: "external",
								title: () => "文件",
								loading: "bytes-complete",
								wrap: false,
							}),
						"lab-mbot: binary document preview metadata",
					);
				} catch {
					/* ignore */
				}
			});
			ctx.effect(
				() =>
					ctx.slots.inject("sidebar.right.tab.document", () =>
						ctx.slots.register(
							{
								name: "sidebar.right.tab.document",
								key: BINARY_PREVIEW_ID,
							},
							BinaryFileBody,
						),
					),
				"lab-mbot: binary document preview body",
			);
		}

		/** 提取交付卡片 `PresentedFileCard` 绑定的精确工作区路径（优先 React fiber `file.path`，回退 `button[title]`）。 */
		function resolvePresentedCardPath(card) {
			if (!card || typeof card !== "object") return "";
			try {
				const keys = Object.keys(card);
				const fiberKey = keys.find(
					(k) => k.startsWith("__reactFiber$") || k.startsWith("__reactInternalInstance$"),
				);
				let cur = fiberKey ? card[fiberKey] : null;
				for (let hops = 0; hops < 12 && cur; hops += 1) {
					const p = cur.memoizedProps?.file?.path;
					if (typeof p === "string" && p.trim()) return p.trim();
					cur = cur.return;
				}
			} catch {
				/* ignore */
			}
			const previewBtn = card.querySelector?.("button[title]");
			const rawTitle = previewBtn?.getAttribute?.("title") || "";
			return rawTitle.trim();
		}

		/**
		 * 交付卡片下载按钮 + 图片预览点击缩放 + 同路径文件覆盖后自动重读：
		 *   1. 给每张 `[data-presented-file="true"]` 注入浏览器下载按钮（走 `/mbot-auth/file-download`）；
		 *   2. 点击 `[data-image-preview] img` 切换自适应 / 1:1 原尺寸；
		 *   3. 记录当前会话已经打开过的侧栏预览 URL，再次点击同名交付卡片时主动触发一次刷新，
		 *      避免远程文件被覆盖写后仍显示旧缓存图像。
		 */
		function installDeliverableAndPreviewPolish() {
			if (typeof document === "undefined") return () => {};

			const activeSessionId = () => {
				try {
					const m = (window.location?.pathname || "").match(/\/(session-[^/?#]+)/);
					return m ? decodeURIComponent(m[1]) : "";
				} catch {
					return "";
				}
			};

			const seenPreviewUrls = new Set();
			let lastReloadAt = 0;

			const recordVisiblePreviews = () => {
				const nodes = document.querySelectorAll?.("[data-textpreview-url]");
				if (!nodes) return;
				for (const node of nodes) {
					const u = node.getAttribute("data-textpreview-url");
					if (u) seenPreviewUrls.add(u);
				}
			};

			const syncPresentedCards = () => {
				const sid = activeSessionId();
				if (!sid) return;
				const cards = document.querySelectorAll?.('[data-presented-file="true"]');
				if (!cards || cards.length === 0) return;
				for (const card of cards) {
					const filePath = resolvePresentedCardPath(card);
					if (!filePath) continue;
					const dlUrl = buildFileDownloadUrl(sid, filePath);
					if (!dlUrl) continue;
					let dl = card.querySelector(":scope [data-mbot-deliv-dl='true']");
					if (!dl) {
						const buttons = card.querySelectorAll("button");
						const openBtn = buttons.length > 1 ? buttons[1] : null;
						const host = openBtn?.parentElement;
						if (!host) continue;
						dl = document.createElement("a");
						dl.className = "mbot-deliv-dl";
						dl.dataset.mbotDelivDl = "true";
						dl.setAttribute("download", mentionBasename(filePath) || "download");
						dl.setAttribute("title", `下载 ${mentionBasename(filePath) || filePath}`);
						dl.setAttribute("aria-label", `下载 ${mentionBasename(filePath) || filePath}`);
						dl.innerHTML =
							'<svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
							'<path d="M8 2.5V10.2M8 10.2L5 7.3M8 10.2L11 7.3M3 12.8H13" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>' +
							"</svg><span>下载</span>";
						dl.addEventListener("click", (ev) => {
							ev.stopPropagation();
						});
						host.appendChild(dl);
					}
					if (dl.getAttribute("href") !== dlUrl) {
						dl.setAttribute("href", dlUrl);
						dl.setAttribute("download", mentionBasename(filePath) || "download");
					}
				}
			};

			const onDocumentClick = (event) => {
				const target = event?.target;
				if (!target || typeof target.closest !== "function") return;

				/* 1. 点击图片预览切换自适应 / 1:1 原尺寸 */
				const imgWrap = target.closest("[data-image-preview]");
				if (imgWrap && target.tagName === "IMG") {
					if (imgWrap.getAttribute("data-mbot-zoom") === "actual") {
						imgWrap.removeAttribute("data-mbot-zoom");
					} else {
						imgWrap.setAttribute("data-mbot-zoom", "actual");
					}
					return;
				}

				/* 2. 点击交付卡片打开文件时，若该文件标签页此前已打开过，触发一次重读 */
				if (target.closest("[data-mbot-deliv-dl='true']")) return;
				const card = target.closest('[data-presented-file="true"]');
				if (!card) return;
				const clickedPath = resolvePresentedCardPath(card);
				if (!clickedPath) return;
				const clickedBase = mentionBasename(clickedPath);
				const wasSeenBefore = Array.from(seenPreviewUrls).some((u) => {
					const parsed = parseSessionFileAddress(u);
					if (!parsed) return false;
					return parsed.path === clickedPath || (clickedBase && mentionBasename(parsed.path) === clickedBase);
				});
				const hasExistingTabChip = (() => {
					const sidebar = document.querySelector("[data-sidebar-right-panel]");
					if (!sidebar || !clickedBase) return false;
					for (const el of sidebar.querySelectorAll("button, [role='tab']")) {
						const txt = (el.textContent || "").trim();
						if (txt === clickedBase || txt.startsWith(`${clickedBase}`)) return true;
					}
					return false;
				})();
				if (!wasSeenBefore && !hasExistingTabChip) return;
				setTimeout(() => {
					const now = Date.now();
					if (now - lastReloadAt < 500) return;
					const panel = document.querySelector("[data-textpreview-state='text']");
					if (!panel) return;
					const pathEl = panel.querySelector("[data-textpreview-path]");
					const shownPath = (pathEl?.getAttribute("title") || "").trim();
					const panelUrl = panel.getAttribute("data-textpreview-url") || "";
					const parsed = parseSessionFileAddress(panelUrl);
					const matches =
						shownPath === clickedPath ||
						parsed?.path === clickedPath ||
						(clickedBase && (mentionBasename(shownPath) === clickedBase || mentionBasename(parsed?.path || "") === clickedBase));
					if (!matches) return;
					const reloadBtn = panel.querySelector('[data-textpreview-tool="reload"]');
					if (reloadBtn && typeof reloadBtn.click === "function") {
						lastReloadAt = now;
						reloadBtn.click();
					}
				}, 120);
			};

			let scheduled = false;
			const scheduleSync = () => {
				if (scheduled) return;
				scheduled = true;
				const run = () => {
					scheduled = false;
					recordVisiblePreviews();
					syncPresentedCards();
				};
				if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
				else setTimeout(run, 16);
			};

			scheduleSync();
			const obs = typeof MutationObserver === "function" ? new MutationObserver(scheduleSync) : null;
			if (obs && document.body) {
				obs.observe(document.body, { childList: true, subtree: true });
			}
			document.addEventListener("click", onDocumentClick, true);
			return () => {
				obs?.disconnect();
				document.removeEventListener("click", onDocumentClick, true);
			};
		}

		/* ════════════════════════════════════════════════════════════════════════
		 * 右侧边栏「子任务 (Subagents)」原生 Tab + 顶栏快捷按钮 + V2 人工追问面板
		 * ════════════════════════════════════════════════════════════════════════ */

		const SUBAGENTS_TAB_ID = "mbot-subagents";
		const SUBAGENTS_TAB_KIND = "subagents";
		const subagentSelectListeners = new Set();
		let pendingSubagentSelectThreadId = "";

		function openSubagentRightPanel(ctx, threadId = "") {
			const tid = String(threadId || "").trim();
			if (tid) {
				pendingSubagentSelectThreadId = tid;
				for (const fn of subagentSelectListeners) {
					try {
						fn(tid);
					} catch {
						/* ignore */
					}
				}
			}
			try {
				const sr = ctx?.reflect?.get?.("sidebarRight", false) ?? ctx?.sidebarRight;
				if (sr && typeof sr.openTab === "function") {
					sr.openTab(SUBAGENTS_TAB_KIND, tid ? { params: { threadId: tid } } : undefined);
					return true;
				}
			} catch {
				/* ignore */
			}
			return false;
		}

		const SUBAGENTS_CSS = `
.mbot-sub-btn {
	appearance: none;
	box-sizing: border-box;
	height: 26px;
	padding: 0 8px;
	border-radius: 7px;
	border: 0.5px solid transparent;
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font: inherit;
	font-size: 12px;
	line-height: 1;
	display: inline-flex;
	align-items: center;
	gap: 5px;
	cursor: pointer;
	white-space: nowrap;
	transition: background-color 0.12s ease, color 0.12s ease, border-color 0.12s ease;
}
.mbot-sub-btn:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.12));
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-sub-btn[data-running="true"] {
	border-color: var(--mbot-ws-border, rgba(16, 185, 129, 0.35));
	background: var(--mbot-ws-bg, rgba(16, 185, 129, 0.08));
	color: var(--mbot-ws-fg, var(--dsw-alias-label-primary, inherit));
}
.mbot-sub-dot {
	width: 6px;
	height: 6px;
	border-radius: 999px;
	display: inline-block;
	flex-shrink: 0;
	background: var(--dsw-alias-label-tertiary, #8e8e93);
}
.mbot-sub-dot[data-status="running"] {
	background: #10b981;
	box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.5);
	animation: mbot-sub-pulse 1.6s infinite;
}
.mbot-sub-dot[data-status="completed"] { background: #10b981; }
.mbot-sub-dot[data-status="failed"] { background: var(--dsw-alias-state-error-primary, #dc2626); }
.mbot-sub-dot[data-status="waiting_input"] { background: #f59e0b; }
.mbot-sub-dot[data-status="cancelled"] { background: var(--dsw-alias-label-tertiary, #8e8e93); }
@keyframes mbot-sub-pulse {
	0% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.5); }
	70% { box-shadow: 0 0 0 4px rgba(16, 185, 129, 0); }
	100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
}
.mbot-sub-count {
	font-size: 10.5px;
	line-height: 15px;
	padding: 0 5px;
	border-radius: 4px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font-variant-numeric: tabular-nums;
}
.mbot-sub-btn[data-running="true"] .mbot-sub-count {
	border-color: currentColor;
	color: inherit;
	opacity: 0.85;
}
.mbot-sub-pane {
	display: flex;
	flex-direction: column;
	height: 100%;
	min-height: 0;
	font-size: 13px;
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-sub-bar {
	display: flex;
	align-items: center;
	justify-content: space-between;
	gap: 8px;
	min-height: 40px;
	padding: 6px 12px;
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.2));
	flex-shrink: 0;
}
.mbot-sub-bar-left {
	display: flex;
	align-items: center;
	gap: 7px;
	min-width: 0;
}
.mbot-sub-bar-title {
	font-weight: 500;
	font-size: 12.5px;
	color: var(--dsw-alias-label-primary, inherit);
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.mbot-sub-bar-actions {
	display: flex;
	align-items: center;
	gap: 4px;
	flex-shrink: 0;
}
.mbot-sub-act {
	appearance: none;
	height: 24px;
	padding: 0 8px;
	border-radius: 6px;
	border: 0.5px solid transparent;
	background: transparent;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font: inherit;
	font-size: 12px;
	line-height: 1;
	display: inline-flex;
	align-items: center;
	gap: 4px;
	cursor: pointer;
	transition: background-color 0.12s ease, color 0.12s ease;
}
.mbot-sub-act:hover:not(:disabled) {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.12));
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-sub-act:disabled {
	opacity: 0.4;
	cursor: not-allowed;
}
.mbot-sub-act[data-danger="true"] {
	color: var(--dsw-alias-state-error-primary, #dc2626);
}
.mbot-sub-act[data-danger="true"]:hover:not(:disabled) {
	background: rgba(220, 38, 38, 0.1);
}
.mbot-sub-scroll {
	flex: 1 1 auto;
	min-height: 0;
	overflow-y: auto;
	padding: 12px 14px;
	display: flex;
	flex-direction: column;
	gap: 10px;
}
.mbot-sub-empty {
	padding: 32px 16px;
	text-align: center;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	line-height: 1.65;
	font-size: 12.5px;
}
.mbot-sub-card {
	appearance: none;
	text-align: left;
	width: 100%;
	padding: 9px 11px;
	border-radius: 8px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.2));
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.045));
	color: var(--dsw-alias-label-primary, inherit);
	font: inherit;
	cursor: pointer;
	display: flex;
	flex-direction: column;
	gap: 5px;
	transition: background-color 0.12s ease, border-color 0.12s ease;
}
.mbot-sub-card:hover {
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.1));
}
.mbot-sub-card-top {
	display: flex;
	align-items: center;
	gap: 6px;
	min-width: 0;
}
.mbot-sub-card-title {
	font-weight: 500;
	font-size: 12.5px;
	flex: 1 1 auto;
	min-width: 0;
	white-space: nowrap;
	overflow: hidden;
	text-overflow: ellipsis;
}
.mbot-sub-pill {
	font-size: 10.5px;
	line-height: 16px;
	padding: 0 5px;
	border-radius: 4px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	white-space: nowrap;
	flex-shrink: 0;
}
.mbot-sub-pill[data-tone="ro"] {
	border-color: var(--mbot-ws-border, rgba(128, 128, 128, 0.3));
	background: var(--mbot-ws-bg, transparent);
	color: var(--mbot-ws-fg, inherit);
}
.mbot-sub-pill[data-tone="running"] {
	border-color: rgba(16, 185, 129, 0.35);
	background: rgba(16, 185, 129, 0.08);
	color: #10b981;
}
.mbot-sub-pill[data-tone="failed"] {
	border-color: rgba(220, 38, 38, 0.35);
	background: rgba(220, 38, 38, 0.08);
	color: var(--dsw-alias-state-error-primary, #dc2626);
}
.mbot-sub-card-sub {
	font-size: 12px;
	color: var(--dsw-alias-label-secondary, inherit);
	opacity: 0.85;
	display: -webkit-box;
	-webkit-line-clamp: 2;
	-webkit-box-orient: vertical;
	overflow: hidden;
	line-height: 1.45;
}
.mbot-sub-card-meta {
	display: flex;
	align-items: center;
	justify-content: space-between;
	font-size: 11px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font-variant-numeric: tabular-nums;
}
.mbot-sub-meta-row {
	display: flex;
	flex-wrap: wrap;
	align-items: center;
	gap: 6px;
	padding: 7px 14px;
	border-bottom: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.16));
	font-size: 11px;
	flex-shrink: 0;
}
.mbot-sub-notice {
	padding: 7px 10px;
	border-radius: 8px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.045));
	color: var(--dsw-alias-label-secondary, inherit);
	font-size: 12px;
	display: flex;
	align-items: center;
	gap: 7px;
}
.mbot-sub-progress {
	padding: 8px 10px;
	border-radius: 8px;
	border: 0.5px solid rgba(16, 185, 129, 0.3);
	background: rgba(16, 185, 129, 0.06);
	font-size: 12px;
	color: var(--dsw-alias-label-primary, inherit);
	display: flex;
	flex-direction: column;
	gap: 5px;
}
.mbot-sub-err {
	padding: 8px 10px;
	border-radius: 8px;
	border: 0.5px solid rgba(220, 38, 38, 0.35);
	background: rgba(220, 38, 38, 0.07);
	color: var(--dsw-alias-state-error-primary, #dc2626);
	font-size: 12px;
	white-space: pre-wrap;
	word-break: break-word;
}
.mbot-sub-msg {
	display: flex;
	flex-direction: column;
	gap: 4px;
	min-width: 0;
}
.mbot-sub-msg[data-role="user"] {
	align-self: flex-end;
	max-width: 92%;
	padding: 8px 12px;
	border-radius: 12px;
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.1));
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.18));
}
.mbot-sub-msg[data-role="assistant"] {
	padding: 2px 2px 4px;
}
.mbot-sub-msg-head {
	display: flex;
	align-items: center;
	justify-content: space-between;
	gap: 8px;
	font-size: 11px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
	font-variant-numeric: tabular-nums;
}
.mbot-sub-msg-body {
	font-size: 13px;
	line-height: 1.58;
	word-break: break-word;
	white-space: pre-wrap;
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-sub-msg-md {
	font-size: 13px;
	line-height: 1.62;
	word-break: break-word;
	color: var(--dsw-alias-label-primary, inherit);
}
.mbot-sub-msg-md > :first-child { margin-top: 0; }
.mbot-sub-msg-md > :last-child { margin-bottom: 0; }
.mbot-sub-traces {
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.22));
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.045));
	border-radius: 8px;
	padding: 6px 10px;
	font-size: 12px;
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-sub-traces summary {
	cursor: pointer;
	user-select: none;
	color: var(--dsw-alias-label-secondary, inherit);
}
.mbot-sub-trace-list {
	margin: 7px 0 2px;
	padding: 0;
	list-style: none;
	display: flex;
	flex-direction: column;
	gap: 4px;
}
.mbot-sub-trace-item {
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 11px;
	line-height: 1.45;
	padding: 4px 7px;
	border-radius: 5px;
	background: var(--dsw-alias-interactive-bg-hover, rgba(128, 128, 128, 0.06));
	color: var(--dsw-alias-label-secondary, inherit);
	word-break: break-word;
}
.mbot-sub-trace-item[data-denied="true"] {
	background: rgba(220, 38, 38, 0.09);
	color: var(--dsw-alias-state-error-primary, #dc2626);
}
.mbot-sub-composer {
	padding: 8px 12px 12px;
	flex-shrink: 0;
}
.mbot-sub-composer-box {
	border-radius: 12px;
	border: 0.5px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.24));
	background: var(--dsw-alias-markdown-code-block, rgba(128, 128, 128, 0.05));
	padding: 8px 10px 7px;
	display: flex;
	flex-direction: column;
	gap: 6px;
	transition: border-color 0.14s ease;
}
.mbot-sub-composer-box:focus-within {
	border-color: var(--dsw-alias-label-tertiary, rgba(128, 128, 128, 0.45));
}
.mbot-sub-textarea {
	width: 100%;
	box-sizing: border-box;
	min-height: 44px;
	max-height: 140px;
	resize: none;
	border: none;
	background: transparent;
	color: var(--dsw-alias-label-primary, inherit);
	padding: 0;
	font: inherit;
	font-size: 13px;
	line-height: 1.5;
}
.mbot-sub-textarea:focus {
	outline: none;
}
.mbot-sub-textarea::placeholder {
	color: var(--dsw-alias-label-tertiary, #8e8e93);
}
.mbot-sub-composer-foot {
	display: flex;
	align-items: center;
	justify-content: space-between;
	gap: 8px;
}
.mbot-sub-hint {
	font-size: 11px;
	color: var(--dsw-alias-label-tertiary, #8e8e93);
}
.mbot-sub-send {
	appearance: none;
	width: 26px;
	height: 26px;
	padding: 0;
	border-radius: 999px;
	border: none;
	background: var(--dsw-alias-brand-primary, #4f6ef7);
	color: #ffffff;
	display: inline-flex;
	align-items: center;
	justify-content: center;
	cursor: pointer;
	transition: opacity 0.12s ease, transform 0.12s ease;
}
.mbot-sub-send:hover:not(:disabled) {
	opacity: 0.9;
}
.mbot-sub-send:disabled {
	opacity: 0.35;
	cursor: not-allowed;
}
`;

		function ensureSubagentsStyles() {
			if (typeof document === "undefined") return;
			if (document.getElementById("lab-subagents-css")) return;
			const style = document.createElement("style");
			style.id = "lab-subagents-css";
			style.textContent = SUBAGENTS_CSS;
			document.head.appendChild(style);
		}

		function SubagentGlyph(props) {
			const size = props?.size || 14;
			return jsxRuntime.jsxs("svg", {
				width: size,
				height: size,
				viewBox: "0 0 16 16",
				fill: "none",
				"aria-hidden": true,
				className: props?.className,
				children: [
					jsxRuntime.jsx("circle", { cx: 4, cy: 3.5, r: 1.8, stroke: "currentColor", strokeWidth: 1.35 }),
					jsxRuntime.jsx("circle", { cx: 12, cy: 6.5, r: 1.8, stroke: "currentColor", strokeWidth: 1.35 }),
					jsxRuntime.jsx("circle", { cx: 12, cy: 12.5, r: 1.8, stroke: "currentColor", strokeWidth: 1.35 }),
					jsxRuntime.jsx("path", {
						d: "M4 5.3V11C4 11.9 4.7 12.5 5.6 12.5H10.2M4 6.5H10.2",
						stroke: "currentColor",
						strokeWidth: 1.3,
						strokeLinecap: "round",
					}),
				],
			});
		}

		function formatSubagentStatusLabel(status) {
			const s = String(status || "").toLowerCase();
			if (s === "running") return "运行中";
			if (s === "completed") return "已完成";
			if (s === "failed") return "失败";
			if (s === "cancelled") return "已取消";
			if (s === "waiting_input") return "等待输入";
			return s || "未知";
		}

		function formatSubagentShortTime(raw) {
			if (!raw) return "";
			const d = new Date(raw);
			if (Number.isNaN(d.getTime())) return "";
			const hh = String(d.getHours()).padStart(2, "0");
			const mm = String(d.getMinutes()).padStart(2, "0");
			return `${hh}:${mm}`;
		}

		function groupSubagentEvents(events) {
			const out = [];
			let traceBuf = [];
			const flushTraces = () => {
				if (traceBuf.length > 0) {
					out.push({ kind: "trace_group", items: traceBuf, key: `tg-${traceBuf[0].seq}` });
					traceBuf = [];
				}
			};
			for (const ev of Array.isArray(events) ? events : []) {
				if (ev?.kind === "tool_trace") {
					traceBuf.push(ev);
				} else if (ev?.kind === "user_message" || ev?.kind === "assistant_message") {
					flushTraces();
					out.push({ kind: "message", ev, key: `msg-${ev.seq}` });
				}
			}
			flushTraces();
			return out;
		}

		function installSubagentsRightPanel(ctx) {
			ensureSubagentsStyles();

			function SubagentsTabTitle({ useTabInfo }) {
				const { tab } = useTabInfo();
				return jsxRuntime.jsxs(react.Fragment || "span", {
					children: [
						jsxRuntime.jsx(SubagentGlyph, { size: 14, className: "mbot-sub-tab-icon" }),
						" ",
						tab?.title || "子任务",
					],
				});
			}

			function SubagentsPanelBody({ useTabInfo, sessionId }) {
				const tabInfo = typeof useTabInfo === "function" ? useTabInfo() : null;
				const navThreadId = String(tabInfo?.navigation?.params?.threadId || "").trim();
				const [items, setItems] = react.useState([]);
				const [parentBusy, setParentBusy] = react.useState(false);
				const [loadingList, setLoadingList] = react.useState(false);
				const [listError, setListError] = react.useState("");
				const [selectedTid, setSelectedTid] = react.useState(
					() => navThreadId || pendingSubagentSelectThreadId || "",
				);
				const [detail, setDetail] = react.useState(null);
				const [loadingDetail, setLoadingDetail] = react.useState(false);
				const [detailError, setDetailError] = react.useState("");
				const [draft, setDraft] = react.useState("");
				const [sending, setSending] = react.useState(false);
				const [cancelling, setCancelling] = react.useState(false);
				const [actionErr, setActionErr] = react.useState("");

				const activeSid = react.useMemo(() => {
					const direct = String(sessionId || "").trim();
					if (direct) return direct;
					try {
						const m = (window.location?.pathname || "").match(/\/(session-[^/?#]+)/);
						return m ? decodeURIComponent(m[1]) : "";
					} catch {
						return "";
					}
				}, [sessionId]);

				useEffectSafe(() => {
					if (navThreadId) {
						pendingSubagentSelectThreadId = "";
						setSelectedTid(navThreadId);
					}
				}, [navThreadId]);

				useEffectSafe(() => {
					const onSelect = (tid) => {
						pendingSubagentSelectThreadId = "";
						setSelectedTid(tid);
					};
					subagentSelectListeners.add(onSelect);
					return () => subagentSelectListeners.delete(onSelect);
				}, []);

				const fetchList = react.useCallback(
					async (silent = false) => {
						if (!activeSid) {
							setItems([]);
							return;
						}
						if (!silent) setLoadingList(true);
						try {
							const resp = await fetch(
								`/mbot-auth/subagents/list?sessionId=${encodeURIComponent(activeSid)}`,
								{ credentials: "same-origin" },
							);
							const data = await resp.json();
							if (data?.ok) {
								setItems(Array.isArray(data.subagents) ? data.subagents : []);
								setParentBusy(Boolean(data.parent_busy));
								setListError("");
							} else {
								setListError(String(data?.error || "读取子任务列表失败"));
							}
						} catch (err) {
							setListError(String(err?.message || err));
						} finally {
							if (!silent) setLoadingList(false);
						}
					},
					[activeSid],
				);

				const fetchDetail = react.useCallback(
					async (tid, silent = false) => {
						if (!tid) return;
						if (!silent) setLoadingDetail(true);
						try {
							const qs = new URLSearchParams({ threadId: tid });
							if (activeSid) qs.set("sessionId", activeSid);
							const resp = await fetch(`/mbot-auth/subagents/detail?${qs.toString()}`, {
								credentials: "same-origin",
							});
							const data = await resp.json();
							if (data?.ok && data.detail) {
								setDetail(data.detail);
								setDetailError("");
							} else {
								setDetailError(String(data?.error || "读取子任务详情失败"));
							}
						} catch (err) {
							setDetailError(String(err?.message || err));
						} finally {
							if (!silent) setLoadingDetail(false);
						}
					},
					[activeSid],
				);

				useEffectSafe(() => {
					setSelectedTid(navThreadId || pendingSubagentSelectThreadId || "");
					setDetail(null);
					setActionErr("");
					void fetchList(false);
				}, [activeSid]);

				useEffectSafe(() => {
					if (selectedTid) {
						setActionErr("");
						void fetchDetail(selectedTid, false);
					} else {
						setDetail(null);
					}
				}, [selectedTid, fetchDetail]);

				const anyRunning = items.some((r) => r?.status === "running") || detail?.status === "running";
				useEffectSafe(() => {
					const intervalMs = anyRunning ? 2_500 : 8_000;
					const timer = setInterval(() => {
						if (typeof document !== "undefined" && document.hidden) return;
						void fetchList(true);
						if (selectedTid) void fetchDetail(selectedTid, true);
					}, intervalMs);
					return () => clearInterval(timer);
				}, [anyRunning, selectedTid, fetchList, fetchDetail]);

				const onSendFollowup = async () => {
					const text = draft.trim();
					if (!text || !selectedTid || sending) return;
					setSending(true);
					setActionErr("");
					try {
						const resp = await fetch("/mbot-auth/subagents/followup", {
							method: "POST",
							credentials: "same-origin",
							headers: { "content-type": "application/json" },
							body: JSON.stringify({
								sessionId: activeSid,
								threadId: selectedTid,
								content: text,
							}),
						});
						const data = await resp.json();
						if (!data?.ok) {
							setActionErr(String(data?.error || "发送追问失败"));
						} else {
							setDraft("");
							void fetchDetail(selectedTid, true);
							void fetchList(true);
						}
					} catch (err) {
						setActionErr(String(err?.message || err));
					} finally {
						setSending(false);
					}
				};

				const onCancelSubagent = async () => {
					if (!selectedTid || cancelling) return;
					setCancelling(true);
					setActionErr("");
					try {
						const resp = await fetch("/mbot-auth/subagents/cancel", {
							method: "POST",
							credentials: "same-origin",
							headers: { "content-type": "application/json" },
							body: JSON.stringify({
								sessionId: activeSid,
								threadId: selectedTid,
							}),
						});
						const data = await resp.json();
						if (!data?.ok) {
							setActionErr(String(data?.error || "停止失败"));
						} else {
							void fetchDetail(selectedTid, true);
							void fetchList(true);
						}
					} catch (err) {
						setActionErr(String(err?.message || err));
					} finally {
						setCancelling(false);
					}
				};

				const runningCount = items.filter((r) => r?.status === "running").length;

				/* ── Detail View ── */
				if (selectedTid) {
					const isRunning = detail?.status === "running";
					const label = detail?.agent ? `${detail.runner}:${detail.agent}` : detail?.runner || "subagent";
					const grouped = groupSubagentEvents(detail?.events || []);
					const progress = detail?.progress || null;
					const planEntries = Array.isArray(progress?.plan) ? progress.plan : [];
					const MarkdownText = nativeMarkdownText || null;

					return jsxRuntime.jsxs("div", {
						className: "mbot-sub-pane",
						"data-mbot-subagents-pane": "detail",
						children: [
							jsxRuntime.jsxs("div", {
								className: "mbot-sub-bar",
								children: [
									jsxRuntime.jsxs("div", {
										className: "mbot-sub-bar-left",
										children: [
											jsxRuntime.jsx("button", {
												type: "button",
												className: "mbot-sub-act",
												onClick: () => setSelectedTid(""),
												children: "← 列表",
											}),
											jsxRuntime.jsx("span", {
												className: "mbot-sub-dot",
												"data-status": detail?.status || "running",
											}),
											jsxRuntime.jsx("span", {
												className: "mbot-sub-bar-title",
												title: detail?.title || selectedTid,
												children: detail?.title || selectedTid,
											}),
										],
									}),
									jsxRuntime.jsxs("div", {
										className: "mbot-sub-bar-actions",
										children: [
											isRunning &&
												jsxRuntime.jsx("button", {
													type: "button",
													className: "mbot-sub-act",
													"data-danger": "true",
													disabled: cancelling,
													onClick: onCancelSubagent,
													children: cancelling ? "停止中…" : "停止",
												}),
											jsxRuntime.jsx("button", {
												type: "button",
												className: "mbot-sub-act",
												onClick: () => void fetchDetail(selectedTid, false),
												children: "刷新",
											}),
										],
									}),
								],
							}),
							detail &&
								jsxRuntime.jsxs("div", {
									className: "mbot-sub-meta-row",
									children: [
										jsxRuntime.jsx("span", { className: "mbot-sub-pill", children: label }),
										jsxRuntime.jsx("span", {
											className: "mbot-sub-pill",
											"data-tone":
												detail.status === "running"
													? "running"
													: detail.status === "failed"
														? "failed"
														: undefined,
											children: formatSubagentStatusLabel(detail.status),
										}),
										detail.access_mode === "read_only" &&
											jsxRuntime.jsx("span", {
												className: "mbot-sub-pill",
												"data-tone": "ro",
												children: "只读",
											}),
										jsxRuntime.jsx("span", {
											className: "mbot-sub-pill",
											children: `${detail.turn_count || 1} 轮`,
										}),
									],
								}),
							jsxRuntime.jsxs("div", {
								className: "mbot-sub-scroll",
								children: [
									detailError && jsxRuntime.jsx("div", { className: "mbot-sub-err", children: detailError }),
									actionErr && jsxRuntime.jsx("div", { className: "mbot-sub-err", children: actionErr }),
									loadingDetail && !detail && jsxRuntime.jsx("div", { className: "mbot-sub-empty", children: "正在加载子任务…" }),
									isRunning &&
										jsxRuntime.jsxs("div", {
											className: "mbot-sub-progress",
											children: [
												jsxRuntime.jsxs("div", {
													children: [
														"正在执行",
														progress?.step_count ? ` · 第 ${progress.step_count} 步` : "",
														progress?.current_tool ? ` · ${progress.current_tool}` : "",
													],
												}),
												planEntries.length > 0 &&
													jsxRuntime.jsx("ul", {
														className: "mbot-sub-trace-list",
														children: planEntries.slice(0, 6).map((p, i) =>
															jsxRuntime.jsx(
																"li",
																{
																	className: "mbot-sub-trace-item",
																	children: `[${p?.status || "pending"}] ${p?.content || p?.title || ""}`,
																},
																i,
															),
														),
													}),
											],
										}),
									detail?.error &&
										jsxRuntime.jsx("div", {
											className: "mbot-sub-err",
											children: `错误：${detail.error}`,
										}),
									grouped.length === 0 && !loadingDetail && detail &&
										jsxRuntime.jsx("div", {
											className: "mbot-sub-empty",
											children: isRunning ? "子任务正在处理第一轮，稍后自动刷新…" : "暂无事件记录",
										}),
									grouped.map((block) => {
										if (block.kind === "trace_group") {
											const deniedCnt = block.items.filter(
												(t) => t?.payload?.status === "denied",
											).length;
											return jsxRuntime.jsxs(
												"details",
												{
													className: "mbot-sub-traces",
													open: deniedCnt > 0,
													children: [
														jsxRuntime.jsx("summary", {
															children:
																`工具与权限轨迹（${block.items.length} 条` +
																(deniedCnt > 0 ? `，${deniedCnt} 条被拒绝` : "") +
																"）",
														}),
														jsxRuntime.jsx("ul", {
															className: "mbot-sub-trace-list",
															children: block.items.map((t) =>
																jsxRuntime.jsx(
																	"li",
																	{
																		className: "mbot-sub-trace-item",
																		"data-denied": t?.payload?.status === "denied" ? "true" : undefined,
																		children: t.text || t?.payload?.title || "tool",
																	},
																	t.seq,
																),
															),
														}),
													],
												},
												block.key,
											);
										}
										const ev = block.ev;
										const isUser = ev.kind === "user_message";
										const bodyText = String(ev.text || ev?.payload?.content || "");
										return jsxRuntime.jsxs(
											"div",
											{
												className: "mbot-sub-msg",
												"data-role": isUser ? "user" : "assistant",
												children: [
													jsxRuntime.jsxs("div", {
														className: "mbot-sub-msg-head",
														children: [
															jsxRuntime.jsx("span", {
																children: isUser ? "指令 / 追问" : label,
															}),
															jsxRuntime.jsx("span", {
																children: formatSubagentShortTime(ev.created_at),
															}),
														],
													}),
													!isUser && MarkdownText
														? jsxRuntime.jsx("div", {
																className: "mbot-sub-msg-md",
																children: jsxRuntime.jsx(MarkdownText, {
																	text: bodyText,
																	labels: DIGEST_MARKDOWN_LABELS,
																}),
															})
														: jsxRuntime.jsx("div", {
																className: "mbot-sub-msg-body",
																children: bodyText,
															}),
												],
											},
											block.key,
										);
									}),
								],
							}),
							jsxRuntime.jsx("div", {
								className: "mbot-sub-composer",
								children: jsxRuntime.jsxs("div", {
									className: "mbot-sub-composer-box",
									children: [
										jsxRuntime.jsx("textarea", {
											className: "mbot-sub-textarea",
											value: draft,
											disabled: isRunning || sending,
											placeholder: isRunning
												? "子任务运行中，请等待本轮完成或先停止…"
												: "向该子任务继续追问…（Ctrl / ⌘ + Enter 发送）",
											onChange: (e) => setDraft(e.target.value),
											onKeyDown: (e) => {
												if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
													e.preventDefault();
													void onSendFollowup();
												}
											},
										}),
										jsxRuntime.jsxs("div", {
											className: "mbot-sub-composer-foot",
											children: [
												jsxRuntime.jsx("span", {
													className: "mbot-sub-hint",
													children: parentBusy
														? "主对话正在后台处理结果…"
														: "追问结果会自动同步到主对话上下文",
												}),
												jsxRuntime.jsx("button", {
													type: "button",
													className: "mbot-sub-send",
													disabled: isRunning || sending || !draft.trim(),
													title: "发送追问 (Ctrl / ⌘ + Enter)",
													"aria-label": "发送追问",
													onClick: onSendFollowup,
													children: jsxRuntime.jsx("svg", {
														width: 14,
														height: 14,
														viewBox: "0 0 16 16",
														fill: "none",
														"aria-hidden": true,
														children: jsxRuntime.jsx("path", {
															d: "M8 12.5V3.5M8 3.5L4.5 7M8 3.5L11.5 7",
															stroke: "currentColor",
															strokeWidth: 1.65,
															strokeLinecap: "round",
															strokeLinejoin: "round",
														}),
													}),
												}),
											],
										}),
									],
								}),
							}),
						],
					});
				}

				/* ── List View ── */
				return jsxRuntime.jsxs("div", {
					className: "mbot-sub-pane",
					"data-mbot-subagents-pane": "list",
					children: [
						jsxRuntime.jsxs("div", {
							className: "mbot-sub-bar",
							children: [
								jsxRuntime.jsxs("div", {
									className: "mbot-sub-bar-left",
									children: [
										jsxRuntime.jsx("span", { className: "mbot-sub-bar-title", children: "附属子任务" }),
										jsxRuntime.jsx("span", {
											className: "mbot-sub-count",
											children: runningCount > 0 ? `${runningCount} 运行中 / ${items.length}` : String(items.length),
										}),
									],
								}),
								jsxRuntime.jsx("button", {
									type: "button",
									className: "mbot-sub-act",
									onClick: () => void fetchList(false),
									children: "刷新",
								}),
							],
						}),
							jsxRuntime.jsxs("div", {
								className: "mbot-sub-scroll",
								children: [
									parentBusy &&
										jsxRuntime.jsxs("div", {
											className: "mbot-sub-notice",
											children: [
												jsxRuntime.jsx("span", { className: "mbot-sub-dot", "data-status": "running" }),
												jsxRuntime.jsx("span", { children: "主对话正在后台消化子任务结果，完成后自动同步…" }),
											],
										}),
									listError && jsxRuntime.jsx("div", { className: "mbot-sub-err", children: listError }),
								loadingList && items.length === 0 &&
									jsxRuntime.jsx("div", { className: "mbot-sub-empty", children: "正在读取子任务…" }),
								!loadingList && items.length === 0 &&
									jsxRuntime.jsx("div", {
										className: "mbot-sub-empty",
										children: "当前话题还没有派生的子任务。当主 Agent 调用 create_subagent（如 agy 或内置子 Agent）后，子任务会作为附属 Thread 出现在这里，可实时查看进度与多轮追问。",
									}),
								items.map((row) => {
									const label = row.agent ? `${row.runner}:${row.agent}` : row.runner || "native";
									const prog = row.progress;
									const preview =
										row.status === "running" && prog?.current_tool
											? `第 ${prog.step_count || 1} 步 · ${prog.current_tool}`
											: row.error
												? `失败：${row.error}`
												: row.result_preview || row.task_description || "";
									return jsxRuntime.jsxs(
										"button",
										{
											type: "button",
											className: "mbot-sub-card",
											onClick: () => setSelectedTid(row.thread_id),
											children: [
												jsxRuntime.jsxs("div", {
													className: "mbot-sub-card-top",
													children: [
														jsxRuntime.jsx("span", {
															className: "mbot-sub-dot",
															"data-status": row.status,
														}),
														jsxRuntime.jsx("span", {
															className: "mbot-sub-card-title",
															children: row.title || row.thread_id,
														}),
														jsxRuntime.jsx("span", {
															className: "mbot-sub-pill",
															children: label,
														}),
														row.access_mode === "read_only" &&
															jsxRuntime.jsx("span", {
																className: "mbot-sub-pill",
																"data-tone": "ro",
																children: "只读",
															}),
													],
												}),
												preview &&
													jsxRuntime.jsx("div", {
														className: "mbot-sub-card-sub",
														children: preview,
													}),
												jsxRuntime.jsxs("div", {
													className: "mbot-sub-card-meta",
													children: [
														jsxRuntime.jsx("span", {
															children: `${formatSubagentStatusLabel(row.status)} · ${row.turn_count || 1} 轮`,
														}),
														jsxRuntime.jsx("span", {
															children: formatSubagentShortTime(row.updated_at || row.created_at),
														}),
													],
												}),
											],
										},
										row.thread_id,
									);
								}),
							],
						}),
					],
				});
			}

			/* 1. 注册右侧栏原生 Tab 类型（sidebarRightTabs + body + title） */
			ctx.inject(["sidebarRightTabs"], (inner) => {
				try {
					const tabs = inner.get("sidebarRightTabs");
					if (!tabs || typeof tabs.register !== "function") return;
					inner.effect(
						() =>
							tabs.register({
								id: SUBAGENTS_TAB_ID,
								kind: SUBAGENTS_TAB_KIND,
								priority: "extension",
								title: () => "子任务",
								guide: [
									{
										order: 15,
										title: () => "子任务",
										description: () => "查看当前话题附属的 Subagent 进度、轨迹并直接追问",
										icon: SubagentGlyph,
									},
								],
							}),
						"lab-mbot: right sidebar subagents tab definition",
					);
				} catch {
					/* ignore */
				}
			});

			ctx.effect(
				() =>
					ctx.slots.inject("sidebar.right.pane.tab", () =>
						ctx.slots.register(
							{ name: "sidebar.right.pane.tab", key: SUBAGENTS_TAB_ID },
							SubagentsPanelBody,
						),
					),
				"lab-mbot: right sidebar subagents tab body",
			);

			ctx.effect(
				() =>
					ctx.slots.inject("sidebar.right.pane.tab.title", () =>
						ctx.slots.register(
							{ name: "sidebar.right.pane.tab.title", key: SUBAGENTS_TAB_ID },
							SubagentsTabTitle,
						),
					),
				"lab-mbot: right sidebar subagents tab title",
			);

			/* 2. 顶部右上角快捷按钮（与「轨迹」按钮同款无边框样式 + 实时运行中呼吸点与计数） */
			function MbotSubagentsHeaderButton({ sessionId }) {
				const [counts, setCounts] = react.useState({ total: 0, running: 0, parentBusy: false });
				const [fallbackSid, setFallbackSid] = react.useState("");
				const sid = String(sessionId || "").trim() || fallbackSid;

				useEffectSafe(() => {
					if (sessionId || typeof window === "undefined") return undefined;
					const syncPath = () => {
						const m = (window.location?.pathname || "").match(/\/(session-[^/?#]+)/);
						const next = m ? decodeURIComponent(m[1]) : "";
						setFallbackSid((prev) => (prev === next ? prev : next));
					};
					syncPath();
					const timer = setInterval(syncPath, 1_500);
					return () => clearInterval(timer);
				}, [sessionId]);

				useEffectSafe(() => {
					if (!sid) {
						setCounts({ total: 0, running: 0, parentBusy: false });
						return undefined;
					}
					let cancelled = false;
					const poll = async () => {
						if (typeof document !== "undefined" && document.hidden) return;
						try {
							const resp = await fetch(
								`/mbot-auth/subagents/list?sessionId=${encodeURIComponent(sid)}`,
								{ credentials: "same-origin" },
							);
							const data = await resp.json();
							if (!cancelled && data?.ok && Array.isArray(data.subagents)) {
								const total = data.subagents.length;
								const running = data.subagents.filter((r) => r?.status === "running").length;
								const parentBusy = Boolean(data.parent_busy);
								setCounts((prev) =>
									prev.total === total &&
									prev.running === running &&
									prev.parentBusy === parentBusy
										? prev
										: { total, running, parentBusy },
								);
							}
						} catch {
							/* ignore */
						}
					};
					void poll();
					const timer = setInterval(
						() => void poll(),
						counts.running > 0 || counts.parentBusy ? 2_500 : 8_000,
					);
					return () => {
						cancelled = true;
						clearInterval(timer);
					};
				}, [sid, counts.running, counts.parentBusy]);

				const isActive = counts.running > 0 || (counts.parentBusy && counts.total > 0);
				return jsxRuntime.jsxs("button", {
					type: "button",
					className: "mbot-sub-btn",
					"data-running": isActive ? "true" : undefined,
					title: counts.parentBusy
						? "主对话正在后台处理子任务结果，点击在右侧查看"
						: "在右侧边栏查看当前话题的附属子任务",
					onClick: () => openSubagentRightPanel(ctx),
					children: [
						isActive
							? jsxRuntime.jsx("span", { className: "mbot-sub-dot", "data-status": "running" })
							: jsxRuntime.jsx(SubagentGlyph, { size: 13 }),
						jsxRuntime.jsx("span", { children: "子任务" }),
						counts.total > 0 &&
							jsxRuntime.jsx("span", {
								className: "mbot-sub-count",
								children:
									counts.running > 0
										? `${counts.running}/${counts.total}`
										: String(counts.total),
							}),
					],
				});
			}

			ctx.effect(
				() =>
					ctx.slots.inject("conversation.session.header.utilities", () =>
						ctx.slots.register(
							{
								name: "conversation.session.header.utilities",
								id: "mbot-subagents-toggle",
								order: 8,
							},
							MbotSubagentsHeaderButton,
						),
					),
				"lab-mbot: header subagents right-sidebar toggle",
			);
		}

		const inject = ["slots", "sessions"];

		function apply(ctx) {
			ensureMobileStyles();
			applyBrand(ctx);
			setupMobileDrawer();
			installLocaleOverrides(ctx);
			installCommandViewCleanup(ctx);
			installContextNoticeTagging(ctx);
			installCompactToolCalls(ctx);
			installChatFileMentions(ctx);
			installOfficeDocumentPreview(ctx);
			installBinaryDocumentPreview(ctx);
			const wsStore = createWorkspaceTagStore(ctx);
			notifyWorkspaceSwitched = () => wsStore.scheduleAfterSwitch();
			ctx.effect(
				() => () => {
					notifyWorkspaceSwitched = null;
					wsStore.dispose();
				},
				"lab-mbot: workspace tag store lifecycle",
			);
			installDefaultSessionNavigation(ctx, wsStore);
			installTrajectoryToggle(ctx);
			installSubagentsRightPanel(ctx);
			installDigestCardView(ctx, wsStore);
			installWorkspaceTags(ctx, wsStore);
			ctx.effect(() => {
				try {
					return installWorkspaceRootLabel(ctx, wsStore);
				} catch {
					return undefined;
				}
			}, "lab-mbot: workspace root header label");
			ctx.effect(() => {
				try {
					return installDeliverableAndPreviewPolish();
				} catch {
					return undefined;
				}
			}, "lab-mbot: deliverable downloads, image zoom, and preview auto-reload");
		}

		exports._deriveMbotToolModel = deriveMbotToolModel;
		exports._buildExpandedSections = buildExpandedSections;
		exports._deriveWorkspaceTagView = deriveWorkspaceTagView;
		exports._resolveSidebarRowSessionId = resolveSidebarRowSessionId;
		exports._parseDigestCommandNode = parseDigestCommandNode;
		exports._extractChannelBadgeFromId = extractChannelBadgeFromId;
		exports._pickDefaultSessionId = pickMostRecentRealSession;
		exports._parseSessionFileAddress = parseSessionFileAddress;
		exports._formatByteSize = formatByteSize;
		exports._buildFileDownloadUrl = buildFileDownloadUrl;
		exports._OFFICE_PREVIEW_EXTENSIONS = OFFICE_PREVIEW_EXTENSIONS;
		exports._BINARY_PREVIEW_EXTENSIONS = BINARY_PREVIEW_EXTENSIONS;
		exports._classifyOfficeExtension = classifyOfficeExtension;
		exports._buildXlsxSheetGrid = buildXlsxSheetGrid;

		exports.apply = apply;
		exports.inject = inject;
		return module.exports;
	},
});
