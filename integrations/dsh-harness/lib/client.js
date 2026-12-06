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
}
body[data-ds-dark-theme] {
	--mbot-logo-foam: #f4f4f5;
	--mbot-logo-crema: #d49762;
	--mbot-logo-espresso: #525866;
}
[data-slot="sidebar.brand.mark"] > svg:not(.macchiato-mark),
[data-slot="conversation.hero.brand.mark"] > svg:not(.macchiato-mark) { display: none !important; }
[data-slot="sidebar.brand.name"] > svg { display: none !important; }
[class*="heroWorkspaceRow"] { display: none !important; }
[class*="previewBadge"] { display: none !important; }
[class*="callRow"]:empty { display: none !important; }
/* 底部统计条：去掉中圆点「·」，改用极细低对比度竖线分隔并降低视觉抢镜度 */
[class*="_pill"] > [class*="_label"] > [class*="_sep"] {
	font-size: 0 !important;
	line-height: 0;
	display: inline-block;
	width: 1px;
	height: 10px;
	margin: 0 7px;
	vertical-align: -1px;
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
.macchiato-mark { display: block; flex: none; }
.macchiato-brand { display: inline-flex; align-items: center; color: inherit; }
.macchiato-word {
	font-size: 16.5px; font-weight: 600; letter-spacing: -0.025em; line-height: 1;
	text-transform: lowercase;
}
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


		/**
		 * 将右侧「工作区文件」顶部路径栏显示替换为当前 Thread 真实工作区（如 `macbook:/Users/osc7`、
		 * `sii:/...` 或 `/home/m_principal_...`）。仅写 `data-mbot-root` 属性配合 CSS `::before`，
		 * 不改任何 React 托管的 DOM 文本节点。
		 */
		function installWorkspaceRootLabel(ctx) {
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
				if (btn) void sync({ force: true, allowAutoReload: false });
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

		const inject = ["slots", "sessions"];

		function apply(ctx) {
			ensureMobileStyles();
			applyBrand(ctx);
			setupMobileDrawer();
			installLocaleOverrides(ctx);
			installCommandViewCleanup(ctx);
			installChatFileMentions(ctx);
			installDefaultSessionNavigation(ctx);
			ctx.effect(() => {
				try {
					return installWorkspaceRootLabel(ctx);
				} catch {
					return undefined;
				}
			}, "lab-mbot: workspace root header label");
		}

		exports.apply = apply;
		exports.inject = inject;
		return module.exports;
	},
});
