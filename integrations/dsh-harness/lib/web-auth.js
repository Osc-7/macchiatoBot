/**
 * DSH Web 登录页与认证桥（账号密码 + 6 位 Principal 绑定码双模式）。
 *
 * 解决的问题：
 *   原生 DSH 只支持命令行打印一次性 `?token=...` 链接换取 Cookie，未携带 Cookie 访问根路径时
 *   直接返回纯文本 `401 dsh web authentication required`。
 *   挂载本插件后：
 *   1. 未登录浏览器直接打开 `/bot`（或 `/`）会看到与 macchiato Dashboard 同风格的登录页；
 *   2. 支持两种登录方式：
 *      - 账号密码：直接读取并校验 `config/dashboard_auth.yaml`（与 `/console` 共用同一套账号密码）；
 *      - 6 位绑定码：在飞书或 CLI 执行 `/bind dsh` 获取一次性数字码，登录网页的同时自动绑定 Principal；
 *   3. 验证通过后调用 DSH 官方 `HostConnectionService` 签发绑定当前 Host 的持久化 `HttpOnly` Cookie。
 */
import { timingSafeEqual } from "node:crypto";
import { createReadStream, existsSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createGzip } from "node:zlib";
import {
	generateDshExternalId,
	getPinnedThreadEntry,
	labConfig,
	writeDshPrincipalState,
} from "./lab/config.js";
import { resolveOfficeVendorAsset } from "./lab/office-vendor.js";
import { MbotLink, authenticateDsh, clearDshThreadCache, redeemDshBindCode } from "./lab/wire.js";

const OFFICE_VENDOR_DIR = join(dirname(fileURLToPath(import.meta.url)), "vendor-office");

export const name = "lab-mbot-web-auth";
export const inject = ["connection", "webServer"];

const MAX_BODY_BYTES = 16 * 1024;
const RATE_WINDOW_MS = 10 * 60 * 1000;
const RATE_MAX_FAILS = 8;
const failBuckets = new Map();

function safeEqual(a, b) {
	const bufA = Buffer.from(String(a ?? ""), "utf8");
	const bufB = Buffer.from(String(b ?? ""), "utf8");
	if (bufA.byteLength !== bufB.byteLength || bufA.byteLength === 0) return false;
	return timingSafeEqual(bufA, bufB);
}

function clientIpOf(req) {
	const xfwd = req.headers?.["x-real-ip"] || req.headers?.["x-forwarded-for"];
	if (typeof xfwd === "string" && xfwd.trim()) {
		return xfwd.split(",")[0].trim();
	}
	return req.socket?.remoteAddress || "unknown";
}

function isRateLimited(ip) {
	const now = Date.now();
	const list = (failBuckets.get(ip) || []).filter((ts) => now - ts < RATE_WINDOW_MS);
	failBuckets.set(ip, list);
	return list.length >= RATE_MAX_FAILS;
}

function recordAuthFailure(ip) {
	const now = Date.now();
	const list = (failBuckets.get(ip) || []).filter((ts) => now - ts < RATE_WINDOW_MS);
	list.push(now);
	failBuckets.set(ip, list);
}

function clearAuthFailures(ip) {
	failBuckets.delete(ip);
}

function unquoteYamlScalar(raw) {
	const s = String(raw ?? "").trim();
	if (s.startsWith('"')) {
		let out = "";
		for (let i = 1; i < s.length; i += 1) {
			const ch = s[i];
			if (ch === "\\" && i + 1 < s.length) {
				i += 1;
				out += s[i];
				continue;
			}
			if (ch === '"') return out;
			out += ch;
		}
		return out;
	}
	if (s.startsWith("'")) {
		let out = "";
		for (let i = 1; i < s.length; i += 1) {
			const ch = s[i];
			if (ch === "'" && s[i + 1] === "'") {
				i += 1;
				out += "'";
				continue;
			}
			if (ch === "'") return out;
			out += ch;
		}
		return out;
	}
	const hashAt = s.indexOf(" #");
	return (hashAt >= 0 ? s.slice(0, hashAt) : s).trim();
}

/**
 * 解析 `config/dashboard_auth.yaml` 中的 `enabled`、`auth_token` 与 `users`（兼容 list 与 dict 两种格式）。
 * 零外部依赖，离线单测也可直接运行。
 */
export function parseDashboardAuthYaml(text) {
	const lines = String(text ?? "").split(/\r?\n/);
	let enabled = null;
	let authToken = "";
	const users = [];
	let inUsers = false;
	let usersIndent = -1;
	let currentItem = null;

	const flushItem = () => {
		if (currentItem && currentItem.username && currentItem.password) {
			users.push({ username: currentItem.username, password: currentItem.password });
		}
		currentItem = null;
	};

	for (const rawLine of lines) {
		if (!rawLine.trim() || rawLine.trim().startsWith("#")) continue;
		const indent = rawLine.match(/^(\s*)/)[1].length;
		const trimmed = rawLine.trim();

		if (inUsers && indent <= usersIndent) {
			flushItem();
			inUsers = false;
		}

		if (!inUsers) {
			if (/^users\s*:/.test(trimmed)) {
				inUsers = true;
				usersIndent = indent;
				continue;
			}
			const kv = trimmed.match(/^([a-zA-Z0-9_]+)\s*:\s*(.*)$/);
			if (kv) {
				const [, key, valRaw] = kv;
				const val = unquoteYamlScalar(valRaw);
				if (key === "enabled") {
					if (/^(true|1|yes|on)$/i.test(val)) enabled = true;
					else if (/^(false|0|no|off)$/i.test(val)) enabled = false;
				} else if (key === "auth_token") {
					authToken = val;
				}
			}
			continue;
		}

		/* Inside `users:` block */
		if (trimmed.startsWith("- ")) {
			flushItem();
			currentItem = { username: "", password: "" };
			const afterDash = trimmed.slice(2).trim();
			const kv = afterDash.match(/^([a-zA-Z0-9_]+)\s*:\s*(.*)$/);
			if (kv) {
				currentItem[kv[1]] = unquoteYamlScalar(kv[2]);
			}
			continue;
		}
		const kv = trimmed.match(/^([a-zA-Z0-9_.-]+)\s*:\s*(.*)$/);
		if (kv) {
			if (currentItem) {
				currentItem[kv[1]] = unquoteYamlScalar(kv[2]);
			} else {
				const u = kv[1].trim();
				const p = unquoteYamlScalar(kv[2]);
				if (u && p) users.push({ username: u, password: p });
			}
		}
	}
	flushItem();
	return {
		enabled: enabled !== null ? enabled : users.length > 0 || Boolean(authToken),
		authToken,
		users,
	};
}

export function resolveDashboardAuthPath() {
	if (process.env.MACCHIATO_DASHBOARD_AUTH_PATH) {
		return process.env.MACCHIATO_DASHBOARD_AUTH_PATH;
	}
	const root =
		process.env.LAB_MBOT_ROOT ||
		process.env.MACCHIATO_HOME ||
		join(homedir(), "macchiatoBot");
	return join(root, "config/dashboard_auth.yaml");
}

export function verifyPasswordLogin(username, password, { authPath = resolveDashboardAuthPath() } = {}) {
	const user = String(username ?? "").trim();
	const pwd = String(password ?? "");
	if (!pwd) return null;
	if (existsSync(authPath)) {
		const parsed = parseDashboardAuthYaml(readFileSync(authPath, "utf8"));
		if (parsed.enabled === false) return user || "guest";
		for (const entry of parsed.users) {
			if (safeEqual(user, entry.username) && safeEqual(pwd, entry.password)) {
				return entry.username;
			}
		}
		if (parsed.authToken && safeEqual(pwd, parsed.authToken)) {
			return user || "token";
		}
	}
	const fallbackToken = (process.env.DSH_WEB_TOKEN || "").trim();
	if (fallbackToken && safeEqual(pwd, fallbackToken)) {
		return user || "token";
	}
	return null;
}

/**
 * 借助 `HostConnectionService` 公开接口签发绑定当前请求 Host 的 `Set-Cookie`。
 * 不读取任何内部密钥字段，兼容 DSH 版本演进。
 */
export function mintDshSessionCookie(origAuthorizeIndex, origAuthenticatedUrl, reqHeaders) {
	const fullUrl = origAuthenticatedUrl("http://127.0.0.1/");
	const token = new URL(fullUrl).searchParams.get("token");
	if (!token) throw new Error("无法获取 DSH 内部会话签发令牌");
	let setCookieHeader = "";
	const synthReq = {
		method: "GET",
		url: `/?token=${encodeURIComponent(token)}`,
		headers: {
			host: reqHeaders?.host || "127.0.0.1",
		},
	};
	const synthRes = {
		writeHead(_status, headers) {
			if (headers && typeof headers === "object") {
				const raw = headers["set-cookie"] ?? headers["Set-Cookie"];
				if (typeof raw === "string") setCookieHeader = raw;
				else if (Array.isArray(raw) && raw.length > 0) setCookieHeader = String(raw[0]);
			}
		},
		end() {},
	};
	origAuthorizeIndex(synthReq, synthRes);
	if (!setCookieHeader) {
		throw new Error("Cookie 签发失败（请检查 Host 是否在 trustedHosts 白名单内）");
	}
	return setCookieHeader;
}

async function readJsonBody(req) {
	const chunks = [];
	let total = 0;
	for await (const chunk of req) {
		total += chunk.length;
		if (total > MAX_BODY_BYTES) throw new Error("请求体过大");
		chunks.push(chunk);
	}
	const text = Buffer.concat(chunks).toString("utf8").trim();
	return text ? JSON.parse(text) : {};
}

function sendJson(res, status, payload, extraHeaders = {}) {
	const body = JSON.stringify(payload);
	res.writeHead(status, {
		"content-type": "application/json; charset=utf-8",
		"cache-control": "no-store",
		...extraHeaders,
	});
	res.end(body);
}

export function renderLoginPageHtml() {
	const favicon =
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
	return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1" />
  <title>登录 - macchiato</title>
  <link rel="icon" href="${favicon}" />
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f6f7f8;
      --card: #ffffff;
      --surface: #f1f2f4;
      --tab-active: #ffffff;
      --border: rgba(15, 23, 42, 0.09);
      --border-strong: rgba(15, 23, 42, 0.16);
      --text: #14161a;
      --muted: #646a73;
      --focus: #b46d34;
      --btn-bg: #18181b;
      --btn-hover: #27272a;
      --btn-text: #ffffff;
      --danger: #dc2626;
      --danger-bg: rgba(220, 38, 38, 0.08);
      --danger-border: rgba(220, 38, 38, 0.24);
      --shadow: 0 1px 2px rgba(15, 23, 42, 0.04), 0 12px 32px rgba(15, 23, 42, 0.06);
      --tab-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
      --code-bg: rgba(15, 23, 42, 0.06);
      --logo-foam: #d6b89c;
      --logo-crema: #b46d34;
      --logo-espresso: #18181b;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0e1013;
        --card: #15181d;
        --surface: #0f1116;
        --tab-active: #20242c;
        --border: rgba(255, 255, 255, 0.08);
        --border-strong: rgba(255, 255, 255, 0.14);
        --text: #f3f4f6;
        --muted: #8b929e;
        --focus: #d49762;
        --btn-bg: #f4f4f5;
        --btn-hover: #e4e4e7;
        --btn-text: #111317;
        --danger: #f87171;
        --danger-bg: rgba(248, 113, 113, 0.1);
        --danger-border: rgba(248, 113, 113, 0.28);
        --shadow: 0 16px 40px rgba(0, 0, 0, 0.42);
        --tab-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
        --code-bg: rgba(255, 255, 255, 0.08);
        --logo-foam: #f4f4f5;
        --logo-crema: #d49762;
        --logo-espresso: #525866;
      }
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0;
      min-height: 100dvh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    }
    .card {
      width: 100%;
      max-width: 392px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 28px 26px 24px;
      box-shadow: var(--shadow);
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
      margin-bottom: 24px;
    }
    .brand-icon {
      width: 38px;
      height: 38px;
      border-radius: 10px;
      background: var(--surface);
      border: 1px solid var(--border);
      display: grid;
      place-items: center;
      flex: none;
    }
    .brand-title {
      font-size: 18px;
      font-weight: 600;
      letter-spacing: -0.025em;
      line-height: 1.15;
    }
    .subtitle {
      margin: 3px 0 0;
      font-size: 12.5px;
      color: var(--muted);
    }
    .tabs {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 4px;
      background: var(--surface);
      padding: 3px;
      border-radius: 9px;
      border: 1px solid var(--border);
      margin-bottom: 18px;
    }
    .tab {
      border: 0;
      background: transparent;
      color: var(--muted);
      font-size: 13px;
      font-weight: 500;
      padding: 7px 10px;
      border-radius: 7px;
      cursor: pointer;
      transition: background 0.15s ease, color 0.15s ease;
    }
    .tab.active {
      background: var(--tab-active);
      color: var(--text);
      box-shadow: var(--tab-shadow);
    }
    .field {
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin-bottom: 14px;
    }
    .field span {
      font-size: 12.5px;
      font-weight: 500;
      color: var(--muted);
    }
    input {
      width: 100%;
      padding: 10px 12px;
      font-size: 15px;
      color: var(--text);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      outline: none;
      transition: border-color 0.15s, box-shadow 0.15s;
    }
    input:hover { border-color: var(--border-strong); }
    input:focus {
      border-color: var(--focus);
      box-shadow: 0 0 0 2px color-mix(in srgb, var(--focus) 20%, transparent);
    }
    .code-input {
      letter-spacing: 0.28em;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      text-align: center;
      font-size: 18px;
    }
    .error {
      margin: 0 0 12px;
      padding: 9px 11px;
      border-radius: 8px;
      background: var(--danger-bg);
      border: 1px solid var(--danger-border);
      color: var(--danger);
      font-size: 13px;
      display: none;
    }
    .error.show { display: block; }
    .submit {
      width: 100%;
      margin-top: 6px;
      padding: 10px 16px;
      font-size: 14px;
      font-weight: 600;
      color: var(--btn-text);
      background: var(--btn-bg);
      border: 0;
      border-radius: 8px;
      cursor: pointer;
      transition: background 0.15s, opacity 0.15s;
    }
    .submit:hover:not(:disabled) { background: var(--btn-hover); }
    .submit:disabled { opacity: 0.55; cursor: default; }
    .hint {
      margin: 16px 0 0;
      font-size: 12px;
      line-height: 1.55;
      color: var(--muted);
    }
    code {
      padding: 1px 5px;
      border-radius: 4px;
      background: var(--code-bg);
      font-size: 11.5px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }
    .hidden { display: none !important; }
    @media (max-width: 640px) {
      input { font-size: 16px; }
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="brand">
      <div class="brand-icon">
        <svg width="24" height="24" viewBox="0 0 32 32" fill="none" aria-hidden="true">
          <path d="M6.8 7.8 C6.8 6.5 7.9 5.5 9.2 5.5 L22.8 5.5 C24.1 5.5 25.2 6.5 25.2 7.8 L24.85 11.1 C24.78 11.75 24.25 12.2 23.6 12.2 L8.4 12.2 C7.75 12.2 7.22 11.75 7.15 11.1 Z" fill="var(--logo-foam)"/>
          <path d="M7.55 14.4 L24.45 14.4 L23.8 18.8 L8.2 18.8 Z" fill="var(--logo-crema)"/>
          <path d="M8.6 21.0 L23.4 21.0 L22.7 24.2 C22.3 25.9 20.8 27.1 19.0 27.1 L13.0 27.1 C11.2 27.1 9.7 25.9 9.3 24.2 Z" fill="var(--logo-espresso)"/>
        </svg>
      </div>
      <div>
        <div class="brand-title">macchiato</div>
        <p class="subtitle">登录工作台</p>
      </div>
    </div>

    <div class="tabs" role="tablist">
      <button type="button" class="tab active" data-mode="password">账号密码</button>
      <button type="button" class="tab" data-mode="code">6 位验证码</button>
    </div>

    <form id="loginForm">
      <div id="passwordPane">
        <label class="field">
          <span>用户名</span>
          <input id="username" name="username" type="text" autocomplete="username" placeholder="osc7 / admin" />
        </label>
        <label class="field">
          <span>密码</span>
          <input id="password" name="password" type="password" autocomplete="current-password" placeholder="输入密码" />
        </label>
      </div>

      <div id="codePane" class="hidden">
        <label class="field">
          <span>6 位绑定验证码</span>
          <input id="bindCode" name="code" type="text" inputmode="numeric" maxlength="6" class="code-input" placeholder="000000" />
        </label>
        <label class="field">
          <span>设备备注（可选）</span>
          <input id="deviceLabel" name="label" type="text" placeholder="如 macbook / iphone" />
        </label>
      </div>

      <p id="errBox" class="error"></p>
      <button type="submit" id="submitBtn" class="submit">登 录</button>
    </form>

    <p id="hintText" class="hint">
      使用 <code>config/dashboard_auth.yaml</code> 中配置的账号密码登录。
    </p>
  </div>

  <script>
    let mode = "password";
    const tabs = document.querySelectorAll(".tab");
    const pwdPane = document.getElementById("passwordPane");
    const codePane = document.getElementById("codePane");
    const hintText = document.getElementById("hintText");
    const errBox = document.getElementById("errBox");
    const submitBtn = document.getElementById("submitBtn");

    tabs.forEach((btn) => {
      btn.addEventListener("click", () => {
        mode = btn.dataset.mode;
        tabs.forEach((b) => b.classList.toggle("active", b === btn));
        pwdPane.classList.toggle("hidden", mode !== "password");
        codePane.classList.toggle("hidden", mode !== "code");
        errBox.classList.remove("show");
        hintText.innerHTML =
          mode === "password"
            ? '使用 <code>config/dashboard_auth.yaml</code> 中配置的账号密码登录。'
            : '在飞书私聊或 CLI 发送 <code>/bind dsh</code> 获取 6 位一次性验证码，登录同时绑定对应 Principal。';
      });
    });

    document.getElementById("loginForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      errBox.classList.remove("show");
      submitBtn.disabled = true;
      submitBtn.textContent = "验证中…";
      try {
        const basePath = window.location.pathname.endsWith("/")
          ? window.location.pathname
          : window.location.pathname + "/";
        const payload =
          mode === "password"
            ? {
                mode: "password",
                username: document.getElementById("username").value.trim(),
                password: document.getElementById("password").value,
              }
            : {
                mode: "code",
                code: document.getElementById("bindCode").value.trim(),
                label: document.getElementById("deviceLabel").value.trim(),
              };
        const resp = await fetch(basePath + "mbot-auth/login", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) {
          throw new Error(data.error || "验证失败，请重试");
        }
        window.location.replace(basePath);
      } catch (err) {
        errBox.textContent = err.message || "登录失败";
        errBox.classList.add("show");
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "登 录";
      }
    });
  </script>
</body>
</html>`;
}

export function apply(ctx) {
	const connection = ctx.connection;
	const webServer = ctx.webServer;
	if (!connection || !webServer) return;

	const authOwner = connection.browserAuth ?? connection;
	const origAuthorizeIndex = authOwner.authorizeIndex.bind(authOwner);
	const origAuthenticatedUrl = authOwner.authenticatedUrl.bind(authOwner);
	const origConnAuthorizeIndex =
		authOwner !== connection && typeof connection.authorizeIndex === "function"
			? connection.authorizeIndex.bind(connection)
			: null;

	/* 1. 未登录打开首页（`/` 或 `/bot/`）时直接渲染 HTML 登录页，替代原本的 401 文本。 */
	const wrappedAuthorizeIndex = (req, res) => {
		const url = new URL(req.url ?? "/", "http://dsh.local");
		const hasToken = url.searchParams.has("token");
		if (hasToken) {
			const prefix = String(req.headers?.["x-forwarded-prefix"] || "").replace(/\/+$/, "");
			if (!prefix) return origAuthorizeIndex(req, res);
			const origWriteHead = res.writeHead.bind(res);
			res.writeHead = (status, headers) => {
				if (headers && typeof headers === "object" && headers.location === "/") {
					headers = { ...headers, location: `${prefix}/` };
				}
				return origWriteHead(status, headers);
			};
			return origAuthorizeIndex(req, res);
		}

		const probeRes = {
			writeHead() {},
			end() {},
		};
		if (origAuthorizeIndex(req, probeRes)) return true;

		if (req.method !== "GET" && req.method !== "HEAD") {
			res.writeHead(401, { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" });
			res.end("unauthorized");
			return false;
		}
		const html = renderLoginPageHtml();
		res.writeHead(200, {
			"content-type": "text/html; charset=utf-8",
			"cache-control": "no-store",
		});
		res.end(req.method === "HEAD" ? undefined : html);
		return false;
	};

	ctx.effect(() => {
		authOwner.authorizeIndex = wrappedAuthorizeIndex;
		if (origConnAuthorizeIndex) connection.authorizeIndex = wrappedAuthorizeIndex;
		return () => {
			authOwner.authorizeIndex = origAuthorizeIndex;
			if (origConnAuthorizeIndex) connection.authorizeIndex = origConnAuthorizeIndex;
		};
	}, "lab-mbot-web-auth: authorizeIndex login page");

	/* 2. 注册 `/mbot-auth/login` 与 `/mbot-auth/logout` 认证端点。 */
	ctx.effect(
		() =>
			webServer.register({
				kind: "prefix",
				path: "/mbot-auth",
				handler: async (req, res) => {
					const url = new URL(req.url ?? "/", "http://dsh.local");
					const sub = url.pathname.replace(/^\/mbot-auth\/?/, "");
					if (req.method === "POST" && sub === "login") {
						const ip = clientIpOf(req);
						if (isRateLimited(ip)) {
							sendJson(res, 429, { ok: false, error: "尝试次数过多，请 10 分钟后再试" });
							return;
						}
						let body;
						try {
							body = await readJsonBody(req);
						} catch (error) {
							sendJson(res, 400, { ok: false, error: String(error?.message || "请求格式错误") });
							return;
						}
						const mode = String(body?.mode || "password").trim();
						if (mode === "code") {
							const code = String(body?.code || "").trim();
							const label = String(body?.label || "web").trim();
							if (!/^\d{6}$/.test(code)) {
								sendJson(res, 400, { ok: false, error: "请输入 6 位数字绑定验证码" });
								return;
							}
							const config = labConfig();
							const externalId = generateDshExternalId(label || "web");
							let link;
							try {
								link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
								const redeemed = await redeemDshBindCode(link, {
									clientId: "dsh:web-login",
									config,
									code,
									externalId,
									timeoutMs: 10_000,
								});
								writeDshPrincipalState({
									externalId,
									principalId: String(redeemed?.principal_id || ""),
								});
								clearDshThreadCache();
								await import("./workspace-files.js")
									.then((m) => m.invalidateRemoteWorkspaceCache?.())
									.catch(() => {});
								await import("./lab/sync-bus.js")
									.then((m) => m.triggerThreadSync?.())
									.catch(() => {});
							} catch (error) {
								recordAuthFailure(ip);
								sendJson(res, 401, {
									ok: false,
									error: `验证码无效或已过期：${String(error?.message || error)}`,
								});
								return;
							} finally {
								link?.close();
							}
							try {
								const cookie = mintDshSessionCookie(origAuthorizeIndex, origAuthenticatedUrl, req.headers);
								clearAuthFailures(ip);
								sendJson(res, 200, { ok: true, mode: "code" }, { "set-cookie": cookie });
							} catch (error) {
								sendJson(res, 500, { ok: false, error: String(error?.message || error) });
							}
							return;
						}

						/* mode === "password" */
						const verifiedUser = verifyPasswordLogin(body?.username, body?.password);
						if (!verifiedUser) {
							recordAuthFailure(ip);
							sendJson(res, 401, { ok: false, error: "用户名或密码错误" });
							return;
						}
						try {
							const cookie = mintDshSessionCookie(origAuthorizeIndex, origAuthenticatedUrl, req.headers);
							clearAuthFailures(ip);
							sendJson(res, 200, { ok: true, username: verifiedUser }, { "set-cookie": cookie });
						} catch (error) {
							sendJson(res, 500, { ok: false, error: String(error?.message || error) });
						}
						return;
					}

					if ((req.method === "POST" || req.method === "GET") && sub === "logout") {
						const rawCookie = String(req.headers?.cookie || "");
						const clears = [];
						for (const seg of rawCookie.split(";")) {
							const eq = seg.indexOf("=");
							if (eq <= 0) continue;
							const cname = seg.slice(0, eq).trim();
							if (cname.startsWith("dsh-auth-")) {
								clears.push(`${cname}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict`);
							}
						}
						if (req.method === "GET") {
							const prefix = String(req.headers?.["x-forwarded-prefix"] || "").replace(/\/+$/, "");
							res.writeHead(303, {
								"cache-control": "no-store",
								location: `${prefix}/`,
								...(clears.length > 0 ? { "set-cookie": clears } : {}),
							});
							res.end();
							return;
						}
						sendJson(res, 200, { ok: true }, clears.length > 0 ? { "set-cookie": clears } : {});
						return;
					}

					if (req.method === "GET" && sub === "session-workspaces") {
						const probeRes = {
							writeHead() {},
							end() {},
						};
						if (!origAuthorizeIndex(req, probeRes)) {
							sendJson(res, 401, { ok: false, error: "unauthorized" });
							return;
						}
						try {
							const mod = await import("./workspace-files.js");
							const sessions = mod.listSessionWorkspaces();
							sendJson(res, 200, { ok: true, sessions });
						} catch (error) {
							sendJson(res, 200, {
								ok: false,
								sessions: {},
								error: String(error?.message || error),
							});
						}
						return;
					}

					if (req.method === "GET" && sub === "workspace-root") {
						const probeRes = {
							writeHead() {},
							end() {},
						};
						if (!origAuthorizeIndex(req, probeRes)) {
							sendJson(res, 401, { ok: false, error: "unauthorized" });
							return;
						}
						const sessionId = String(url.searchParams.get("sessionId") || "").trim();
						const refresh = url.searchParams.get("refresh") === "1";
						if (!sessionId) {
							sendJson(res, 200, { ok: true, mode: "none", login: "", root: "", online: false, display: "" });
							return;
						}
						try {
							const mod = await import("./workspace-files.js");
							const info = await mod.describeWorkspaceTarget(sessionId, { refresh });
							sendJson(res, 200, { ok: true, ...info });
						} catch (error) {
							sendJson(res, 200, {
								ok: false,
								mode: "none",
								login: "",
								root: "",
								online: false,
								display: "",
								error: String(error?.message || error),
							});
						}
						return;
					}

					if (req.method === "GET" && sub === "file-download") {
						const probeRes = {
							writeHead() {},
							end() {},
						};
						if (!origAuthorizeIndex(req, probeRes)) {
							sendJson(res, 401, { ok: false, error: "unauthorized" });
							return;
						}
						const sessionId = String(url.searchParams.get("sessionId") || "").trim();
						const filePath = String(url.searchParams.get("path") || "").trim();
						if (!sessionId || !filePath) {
							sendJson(res, 400, { ok: false, error: "缺少 sessionId 或 path" });
							return;
						}
						try {
							const mod = await import("./workspace-files.js");
							const file = await mod.readWorkspaceFileBytes(sessionId, filePath);
							const ext = file.fileName.includes(".") ? file.fileName.slice(file.fileName.lastIndexOf(".") + 1).toLowerCase() : "";
							const mimeMap = {
								pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
								ppt: "application/vnd.ms-powerpoint",
								docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
								doc: "application/msword",
								xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
								xls: "application/vnd.ms-excel",
								pdf: "application/pdf",
								png: "image/png",
								jpg: "image/jpeg",
								jpeg: "image/jpeg",
								gif: "image/gif",
								webp: "image/webp",
								svg: "image/svg+xml",
								zip: "application/zip",
								gz: "application/gzip",
								json: "application/json; charset=utf-8",
								md: "text/markdown; charset=utf-8",
								txt: "text/plain; charset=utf-8",
								html: "text/html; charset=utf-8",
								csv: "text/csv; charset=utf-8",
							};
							const contentType = mimeMap[ext] || "application/octet-stream";
							const asciiFallback = file.fileName.replace(/[^\x20-\x7e]/g, "_").replace(/["\\]/g, "_") || "download.bin";
							const encodedUtf8 = encodeURIComponent(file.fileName).replace(/['()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
							res.writeHead(200, {
								"content-type": contentType,
								"content-length": String(file.bytes.length),
								"content-disposition": `attachment; filename="${asciiFallback}"; filename*=UTF-8''${encodedUtf8}`,
								"x-content-type-options": "nosniff",
								"cache-control": "no-store",
							});
							res.end(file.bytes);
						} catch (error) {
							const code = String(error?.code || "");
							const status =
								code === "workspace-file/not-found"
									? 404
									: code === "workspace-file/forbidden"
										? 403
										: code === "workspace-file/too-large"
											? 413
											: 503;
							sendJson(res, status, { ok: false, error: String(error?.message || error) });
						}
						return;
					}

					if (req.method === "GET" && sub.startsWith("office-vendor/")) {
						const probeRes = {
							writeHead() {},
							end() {},
						};
						if (!origAuthorizeIndex(req, probeRes)) {
							sendJson(res, 401, { ok: false, error: "unauthorized" });
							return;
						}
						const rawAssetName = sub.slice("office-vendor/".length);
						const asset = resolveOfficeVendorAsset(rawAssetName, OFFICE_VENDOR_DIR);
						if (!asset || !existsSync(asset.filePath)) {
							sendJson(res, 404, { ok: false, error: "office preview asset not found" });
							return;
						}
						try {
							const st = statSync(asset.filePath);
							const acceptEnc = String(req.headers["accept-encoding"] || "");
							const wantsGzip = /\bgzip\b/i.test(acceptEnc);
							const headers = {
								"content-type": asset.contentType,
								"cache-control": "private, max-age=86400",
								"x-content-type-options": "nosniff",
								vary: "Accept-Encoding",
							};
							if (wantsGzip) {
								headers["content-encoding"] = "gzip";
								res.writeHead(200, headers);
								const stream = createReadStream(asset.filePath);
								const gzip = createGzip({ level: 6 });
								stream.on("error", () => {
									try {
										res.destroy();
									} catch {
										/* ignore */
									}
								});
								gzip.on("error", () => {
									try {
										res.destroy();
									} catch {
										/* ignore */
									}
								});
								stream.pipe(gzip).pipe(res);
							} else {
								headers["content-length"] = String(st.size);
								res.writeHead(200, headers);
								const stream = createReadStream(asset.filePath);
								stream.on("error", () => {
									try {
										res.destroy();
									} catch {
										/* ignore */
									}
								});
								stream.pipe(res);
							}
						} catch (error) {
							sendJson(res, 500, { ok: false, error: String(error?.message || error) });
						}
						return;
					}

					if (sub.startsWith("subagents/")) {
						const probeRes = {
							writeHead() {},
							end() {},
						};
						if (!origAuthorizeIndex(req, probeRes)) {
							sendJson(res, 401, { ok: false, error: "unauthorized" });
							return;
						}
						const action = sub.slice("subagents/".length);
						const config = labConfig();
						const callDaemon = async (sessionId, rpcMethod, rpcParams = {}, timeoutMs = 15_000) => {
							const sid = String(sessionId || "").trim();
							const pinned = sid ? getPinnedThreadEntry(sid) : null;
							const parentTid = String(pinned?.threadId || "").trim();
							if (!parentTid && rpcMethod === "subagent_list") {
								return { parent_thread_id: "", subagents: [] };
							}
							const clientId = `${config.owner || "dsh"}:subagent-ui`;
							const link = await MbotLink.open(config.socket, { timeoutMs: 5_000 });
							try {
								await authenticateDsh(link, {
									clientId,
									config,
									dshSessionId: sid || undefined,
									ensureThread: false,
									timeoutMs: 8_000,
								});
								return await link.request(
									rpcMethod,
									{
										client_id: clientId,
										...(parentTid ? { parent_thread_id: parentTid } : {}),
										...rpcParams,
									},
									{ timeoutMs },
								);
							} finally {
								link.close();
							}
						};

						try {
							if (req.method === "GET" && action === "list") {
								const sessionId = String(url.searchParams.get("sessionId") || "").trim();
								const data = await callDaemon(sessionId, "subagent_list", { limit: 50 });
								sendJson(res, 200, { ok: true, ...data });
								return;
							}
							if (req.method === "GET" && action === "detail") {
								const sessionId = String(url.searchParams.get("sessionId") || "").trim();
								const threadId = String(url.searchParams.get("threadId") || "").trim();
								if (!threadId) {
									sendJson(res, 400, { ok: false, error: "缺少 threadId" });
									return;
								}
								const data = await callDaemon(sessionId, "subagent_detail", { thread_id: threadId });
								sendJson(res, 200, { ok: true, detail: data });
								return;
							}
							if (req.method === "POST" && action === "followup") {
								const body = await readJsonBody(req);
								const sessionId = String(body?.sessionId || "").trim();
								const threadId = String(body?.threadId || "").trim();
								const content = String(body?.content || "").trim();
								if (!threadId || !content) {
									sendJson(res, 400, { ok: false, error: "缺少 threadId 或追问内容" });
									return;
								}
								const data = await callDaemon(
									sessionId,
									"subagent_followup",
									{ thread_id: threadId, content },
									20_000,
								);
								sendJson(res, 200, { ok: true, result: data });
								return;
							}
							if (req.method === "POST" && action === "cancel") {
								const body = await readJsonBody(req);
								const sessionId = String(body?.sessionId || "").trim();
								const threadId = String(body?.threadId || "").trim();
								if (!threadId) {
									sendJson(res, 400, { ok: false, error: "缺少 threadId" });
									return;
								}
								const data = await callDaemon(sessionId, "subagent_cancel", { thread_id: threadId });
								sendJson(res, 200, { ok: true, result: data });
								return;
							}
						} catch (error) {
							sendJson(res, 502, { ok: false, error: String(error?.message || error) });
							return;
						}
					}

					sendJson(res, 404, { ok: false, error: "not found" });
				},
			}),
		"lab-mbot-web-auth: /mbot-auth route",
	);
}
