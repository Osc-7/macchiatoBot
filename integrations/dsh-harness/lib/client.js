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
/* 在 DSH ui-workspace 读取 localStorage 前，默认强制切换为「会话」扁平多 Thread 视图（不按工作区建文件夹分组）。 */
try {
	if (typeof localStorage !== "undefined") {
		const VIEW_KEY = "dsh.workspace.view.v5";
		const raw = localStorage.getItem(VIEW_KEY);
		const parsed = raw ? JSON.parse(raw) : {};
		if (!parsed || typeof parsed !== "object" || parsed.groupBy !== "flat") {
			localStorage.setItem(
				VIEW_KEY,
				JSON.stringify({
					groupBy: "flat",
					orderBy: parsed?.orderBy === "manual" ? "manual" : "updated",
					groupExpansion: parsed?.groupExpansion ?? {},
					sessionOrderByAccount: parsed?.sessionOrderByAccount ?? {},
					sessionUpdatedAtByAccount: parsed?.sessionUpdatedAtByAccount ?? {},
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
		 * 进度计时：长步骤期间界面只有「深度求索中…」，断线重连后尤其像卡死。
		 * 这里在状态文字后面挂一个计时器，明确告诉人「还在跑、已经等了多久」。
		 * 用 DOM 观察而不是内部状态，是为了不依赖 DSH 私有 API；找不到状态就不显示。
		 * ================================================================ */

		const PROGRESS_STATUS = /^(深度求索中|思考中|执行中|等待批准|工作中|Running|Thinking)[…\.\!\s]*$/;

		function installProgressChip() {
			if (window.__labProgressInstalled) return;
			window.__labProgressInstalled = true;

			let startedAt = 0;
			let chip = null;
			let timer = null;

			/** 状态文字（深度求索中…）。 */
			const findStatus = () => {
				const nodes = document.querySelectorAll("span, div");
				for (const node of nodes) {
					if (node.children.length > 0) continue;
					const text = (node.textContent || "").trim();
					if (text.length > 0 && text.length <= 20 && PROGRESS_STATUS.test(text)) return node;
				}
				return null;
			};

			/** 回合进行中的「停止」按钮 —— 工具执行阶段没有状态文字，靠它判断还在跑。 */
			const findStopButton = () =>
				[...document.querySelectorAll("button")].find((button) => /停止|Stop/i.test(button.getAttribute("aria-label") || "")) ?? null;

			/** 返回 {anchor, before}：把计时器插到哪。 */
			const findAnchor = () => {
				const status = findStatus();
				if (status?.parentElement) return { anchor: status, before: false };
				const stop = findStopButton();
				if (stop?.parentElement) return { anchor: stop, before: true };
				return null;
			};

			const tick = () => {
				if (!chip) return;
				const seconds = Math.floor((Date.now() - startedAt) / 1000);
				chip.textContent =
					seconds < 60
						? `· ${seconds}s`
						: `· 已等待 ${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, "0")}s（离开页面也不会中断）`;
			};

			const detach = () => {
				startedAt = 0;
				if (timer) clearInterval(timer);
				timer = null;
				chip?.remove();
				chip = null;
			};

			const attach = () => {
				const target = findAnchor();
				if (!target) {
					detach();
					return;
				}
				const place = () => {
					if (!chip) return;
					if (target.before) target.anchor.parentElement?.insertBefore(chip, target.anchor);
					else target.anchor.parentElement?.insertBefore(chip, target.anchor.nextSibling);
				};
				if (!startedAt) {
					startedAt = Date.now();
					chip = document.createElement("span");
					chip.id = "lab-progress";
					chip.style.cssText = "margin-left:6px;font-size:12px;opacity:.7;font-variant-numeric:tabular-nums";
					place();
					timer = setInterval(tick, 1000);
					tick();
					return;
				}
				/* 节点被重渲染掉了（或从「思考中」换到「工具执行中」）就重新挂 */
				if (chip && !chip.isConnected) place();
			};

			let queued = false;
			const schedule = () => {
				if (queued) return;
				queued = true;
				queueMicrotask(() => {
					queued = false;
					try {
						attach();
					} catch {
						/* 布局变化期间忽略 */
					}
				});
			};

			new MutationObserver(schedule).observe(document.body, {
				subtree: true,
				childList: true,
				characterData: true,
			});
			schedule();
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

		/* ── 品牌与扁平多 Thread 首屏：去掉前置工作区选择条，统一 macchiato 标识 ── */
		const BRAND_CSS = `
[data-slot="sidebar.brand.mark"] > svg:not(.macchiato-mark),
[data-slot="conversation.hero.brand.mark"] > svg:not(.macchiato-mark) { display: none !important; }
[data-slot="sidebar.brand.name"] > svg { display: none !important; }
[class*="heroWorkspaceRow"] { display: none !important; }
[data-files-root] div[data-files-path]:not([data-files-entry])[data-mbot-root] > * { display: none !important; }
[data-files-root] div[data-files-path]:not([data-files-entry])[data-mbot-root]::before {
	content: attr(data-mbot-root);
	display: block;
	overflow: hidden;
	text-overflow: ellipsis;
	white-space: nowrap;
}
.macchiato-brand { display: inline-flex; align-items: center; gap: 8px; color: inherit; }
.macchiato-word {
	font-size: 17px; font-weight: 600; letter-spacing: -0.02em; line-height: 1;
	text-transform: lowercase;
}
.macchiato-badge {
	font-size: 10px; font-weight: 700; letter-spacing: 0.08em; line-height: 1;
	padding: 3px 6px 2px; border-radius: 5px;
	border: 1.5px solid currentColor; opacity: 0.9;
}
`;

		function ensureBrandStyles() {
			if (document.getElementById("lab-brand-css")) return;
			const style = document.createElement("style");
			style.id = "lab-brand-css";
			style.textContent = BRAND_CSS;
			document.head.appendChild(style);
		}

		/** 一杯 macchiato（白色描边，跟随主题色）。 */
		function MacchiatoMark(props) {
			const size = props && props.size ? props.size : 24;
			return jsxRuntime.jsxs("svg", {
				width: size,
				height: size,
				viewBox: "0 0 24 24",
				fill: "none",
				"aria-hidden": true,
				className: "macchiato-mark",
				children: [
					jsxRuntime.jsx("path", {
						d: "M4 10.2h11.4v4.7a5.2 5.2 0 0 1-5.2 5.2H9.2A5.2 5.2 0 0 1 4 14.9v-4.7Z",
						stroke: "currentColor",
						strokeWidth: 1.6,
						strokeLinejoin: "round",
					}),
					jsxRuntime.jsx("path", {
						d: "M15.4 11.2h1.7a2.6 2.6 0 0 1 0 5.2h-1.7",
						stroke: "currentColor",
						strokeWidth: 1.6,
						strokeLinecap: "round",
					}),
					jsxRuntime.jsx("path", {
						d: "M8 6.7c0-1.1 1-1.3 1-2.4M12 6.7c0-1.1 1-1.3 1-2.4",
						stroke: "currentColor",
						strokeWidth: 1.4,
						strokeLinecap: "round",
						opacity: 0.7,
					}),
				],
			});
		}

		function MacchiatoName() {
			return jsxRuntime.jsxs("span", {
				className: "macchiato-brand",
				children: [
					jsxRuntime.jsx("span", { className: "macchiato-word", children: "macchiato" }),
					jsxRuntime.jsx("span", { className: "macchiato-badge", children: "HARNESS" }),
				],
			});
		}

		/* 图标（咖啡杯），同时用于 favicon；内嵌 data URI 免得依赖静态资源 */
		const MACCHIATO_FAVICON =
			"data:image/svg+xml," +
			encodeURIComponent(
				'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">' +
					'<rect width="32" height="32" rx="7" fill="#111214"/>' +
					'<g stroke="#ffffff" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">' +
					'<path d="M8 13h13v6.2a5.6 5.6 0 0 1-5.6 5.6h-1.8A5.6 5.6 0 0 1 8 19.2V13Z"/>' +
					'<path d="M21 14.3h1.7a2.8 2.8 0 0 1 0 5.6H21"/>' +
					'<path d="M12.4 9.4c0-1.2 1.1-1.4 1.1-2.6M16.4 9.4c0-1.2 1.1-1.4 1.1-2.6" opacity=".7"/>' +
					"</g></svg>",
			);

		function applyBrand(ctx) {
			ensureBrandStyles();
			const title = "macchiato harness";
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
			const getSessions = () => ctx.get?.("sessions") ?? ctx.sessions ?? null;
			const cache = new Map();
			const lastShownBySession = new Map();
			let reqSeq = 0;
			let disposed = false;

			const currentSessionId = () => {
				try {
					const fromStore = getSessions()?.list?.getSnapshot?.()?.current;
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
			const bindSessions = (svc) => {
				if (unsubSessions || typeof svc?.list?.subscribe !== "function") return;
				let lastSid = currentSessionId();
				unsubSessions = svc.list.subscribe(() => {
					const nextSid = currentSessionId();
					if (nextSid !== lastSid) {
						lastSid = nextSid;
						void sync({ force: false, allowAutoReload: false });
					}
				});
			};
			bindSessions(getSessions());
			const disposeInject =
				typeof ctx.inject === "function"
					? ctx.inject(["sessions"], (sCtx) => {
							bindSessions(sCtx.sessions);
						})
					: null;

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
				if (typeof disposeInject === "function") disposeInject();
				clearInterval(poll);
			};
		}

		const inject = ["slots"];

		function apply(ctx) {
			ensureMobileStyles();
			applyBrand(ctx);
			setupMobileDrawer();
			installProgressChip();
			ctx.effect(() => installWorkspaceRootLabel(ctx), "lab-mbot: workspace root header label");
		}

		exports.apply = apply;
		exports.inject = inject;
		return module.exports;
	},
});
