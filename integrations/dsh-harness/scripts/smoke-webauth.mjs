#!/usr/bin/env node
/**
 * smoke-webauth.mjs — 验证 DSH 登录页插件（账号密码 + 6 位验证码 + Cookie 签发 + HTML 登录页拦截）。
 */
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PassThrough } from "node:stream";
import { gunzipSync } from "node:zlib";
import { resolveOfficeVendorAsset } from "../lib/lab/office-vendor.js";
import {
	apply as applyWebAuth,
	mintDshSessionCookie,
	parseDashboardAuthYaml,
	verifyPasswordLogin,
} from "../lib/web-auth.js";

/* 1. parseDashboardAuthYaml: list format & dict format */
{
	const listYaml = `
# comment
enabled: true
auth_token: "tok-secret-123"
users:
  - username: alice
    password: "p@ss#1" # inline comment
  - username: 'admin'
    password: 'pw2'
`;
	const parsed1 = parseDashboardAuthYaml(listYaml);
	assert.equal(parsed1.enabled, true);
	assert.equal(parsed1.authToken, "tok-secret-123");
	assert.deepEqual(parsed1.users, [
		{ username: "alice", password: "p@ss#1" },
		{ username: "admin", password: "pw2" },
	]);

	const dictYaml = `
users:
  alice: secretA
  bob: "secretB"
`;
	const parsed2 = parseDashboardAuthYaml(dictYaml);
	assert.equal(parsed2.enabled, true);
	assert.deepEqual(parsed2.users, [
		{ username: "alice", password: "secretA" },
		{ username: "bob", password: "secretB" },
	]);
}

/* 2. verifyPasswordLogin against temp yaml (and live config file shape) */
{
	const dir = mkdtempSync(join(tmpdir(), "dsh-webauth-"));
	try {
		const authFile = join(dir, "dashboard_auth.yaml");
		writeFileSync(
			authFile,
			`enabled: true\nusers:\n  - username: alice\n    password: "my-strong-password"\n`,
			"utf8",
		);
		assert.equal(verifyPasswordLogin("alice", "my-strong-password", { authPath: authFile }), "alice");
		assert.equal(verifyPasswordLogin("alice", "wrong-password", { authPath: authFile }), null);
		assert.equal(verifyPasswordLogin("other", "my-strong-password", { authPath: authFile }), null);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
}

/* 3. apply() + authorizeIndex + mintDshSessionCookie + /mbot-auth/login */
{
	const dir = mkdtempSync(join(tmpdir(), "dsh-webauth-srv-"));
	try {
		const authFile = join(dir, "dashboard_auth.yaml");
		writeFileSync(
			authFile,
			`enabled: true\nusers:\n  - username: alice\n    password: "correct-horse"\n`,
			"utf8",
		);
		process.env.MACCHIATO_DASHBOARD_AUTH_PATH = authFile;

		const launchToken = "test-launch-token-xyz";
		const validCookies = new Set();
		const browserAuth = {
			authenticatedUrl(baseUrl) {
				const u = new URL(baseUrl);
				u.pathname = "/";
				u.searchParams.set("token", launchToken);
				return u.href;
			},
			authorizeIndex(req, res) {
				const u = new URL(req.url ?? "/", "http://dsh.invalid");
				const tok = u.searchParams.get("token");
				const host = req.headers?.host || "127.0.0.1";
				if (tok === launchToken) {
					const cookieVal = `dsh-auth-test=ok-${host}`;
					validCookies.add(cookieVal);
					res.writeHead(303, {
						location: "/",
						"set-cookie": `${cookieVal}; Path=/; HttpOnly; SameSite=Strict`,
					});
					res.end();
					return false;
				}
				const rawCookie = String(req.headers?.cookie || "");
				for (const c of validCookies) {
					if (rawCookie.includes(c)) return true;
				}
				res.writeHead(401, { "content-type": "text/plain" });
				res.end("dsh web authentication required");
				return false;
			},
		};

		let registeredRoute = null;
		const disposers = [];
		const ctx = {
			connection: {
				browserAuth,
				authorizeIndex: (...args) => browserAuth.authorizeIndex(...args),
				authenticatedUrl: (...args) => browserAuth.authenticatedUrl(...args),
			},
			webServer: {
				register(route) {
					registeredRoute = route;
					return () => {
						registeredRoute = null;
					};
				},
			},
			effect(fn) {
				const d = fn();
				if (typeof d === "function") disposers.push(d);
				return d;
			},
		};

		applyWebAuth(ctx);
		assert.ok(registeredRoute, "expected /mbot-auth route to be registered");

		/* Unauthenticated GET / -> 200 HTML login page, returns false so static index isn't served */
		let statusCode = 0;
		let respHeaders = {};
		let respBody = "";
		const allowed = ctx.connection.authorizeIndex(
			{ method: "GET", url: "/", headers: { host: "203.0.113.10" } },
			{
				writeHead(s, h) {
					statusCode = s;
					respHeaders = h;
				},
				end(b = "") {
					respBody = String(b);
				},
			},
		);
		assert.equal(allowed, false);
		assert.equal(statusCode, 200);
		assert.match(String(respHeaders["content-type"]), /text\/html/);
		assert.match(respBody, /macchiato/);
		assert.match(respBody, /6 位验证码/);

		/* POST /mbot-auth/login with valid password -> 200 + Set-Cookie */
		const loginPayload = Buffer.from(
			JSON.stringify({ mode: "password", username: "alice", password: "correct-horse" }),
			"utf8",
		);
		let loginStatus = 0;
		let loginHeaders = {};
		let loginBody = "";
		const loginReq = (async function* () {
			yield loginPayload;
		})();
		loginReq.method = "POST";
		loginReq.url = "/mbot-auth/login";
		loginReq.headers = { host: "203.0.113.10" };
		await registeredRoute.handler(loginReq, {
			writeHead(s, h) {
				loginStatus = s;
				loginHeaders = h;
			},
			end(b = "") {
				loginBody = String(b);
			},
		});
		assert.equal(loginStatus, 200);
		assert.equal(JSON.parse(loginBody).ok, true);
		const setCookie = String(loginHeaders["set-cookie"] || "");
		assert.match(setCookie, /dsh-auth-test=ok-203\.0\.113\.10/);

		/* Authenticated GET / with minted cookie -> returns true so DSH serves SPA index.html */
		const cookiePair = setCookie.split(";")[0];
		const allowedAfter = ctx.connection.authorizeIndex(
			{ method: "GET", url: "/", headers: { host: "203.0.113.10", cookie: cookiePair } },
			{ writeHead() {}, end() {} },
		);
		assert.equal(allowedAfter, true);

		/* ?token=... under /bot prefix rewrites redirect location "/" -> "/bot/" */
		let redirectHeaders = {};
		ctx.connection.authorizeIndex(
			{
				method: "GET",
				url: `/?token=${launchToken}`,
				headers: { host: "203.0.113.10", "x-forwarded-prefix": "/bot" },
			},
			{
				writeHead(_s, h) {
					redirectHeaders = h;
				},
				end() {},
			},
		);
		assert.equal(redirectHeaders.location, "/bot/");

		/* Office vendor allowlist + authenticated streaming route (raw & gzip) */
		assert.equal(resolveOfficeVendorAsset("../web-auth.js", "/tmp"), null);
		assert.equal(resolveOfficeVendorAsset("manifest.json", "/tmp"), null);
		assert.equal(resolveOfficeVendorAsset("sub/jszip.min.js", "/tmp"), null);
		assert.equal(resolveOfficeVendorAsset("jszip.min.js", "/tmp")?.fileName, "jszip.min.js");

		/* Unauthenticated request to /mbot-auth/office-vendor/jszip.min.js -> 401 */
		let unauthStatus = 0;
		await registeredRoute.handler(
			{ method: "GET", url: "/mbot-auth/office-vendor/jszip.min.js", headers: { host: "203.0.113.10" } },
			{
				writeHead(s) {
					unauthStatus = s;
				},
				end() {},
			},
		);
		assert.equal(unauthStatus, 401);

		/* Authenticated disallowed path -> 404 */
		let badAssetStatus = 0;
		await registeredRoute.handler(
			{
				method: "GET",
				url: "/mbot-auth/office-vendor/..%2Fweb-auth.js",
				headers: { host: "203.0.113.10", cookie: cookiePair },
			},
			{
				writeHead(s) {
					badAssetStatus = s;
				},
				end() {},
			},
		);
		assert.equal(badAssetStatus, 404);

		/* Authenticated valid asset with gzip -> 200 + valid JS payload (when vendor-office is populated) */
		const jszipAsset = resolveOfficeVendorAsset("jszip.min.js");
		if (jszipAsset && existsSync(jszipAsset.filePath)) {
			let gzipStatus = 0;
			let gzipHeaders = {};
			const gzipOut = new PassThrough();
			gzipOut.writeHead = (s, h) => {
				gzipStatus = s;
				gzipHeaders = h;
			};
			const gzipChunks = [];
			const gzipDone = new Promise((resolve, reject) => {
				gzipOut.on("data", (c) => gzipChunks.push(c));
				gzipOut.on("end", resolve);
				gzipOut.on("error", reject);
			});
			await registeredRoute.handler(
				{
					method: "GET",
					url: "/mbot-auth/office-vendor/jszip.min.js?v=1",
					headers: { host: "203.0.113.10", cookie: cookiePair, "accept-encoding": "gzip, deflate" },
				},
				gzipOut,
			);
			await gzipDone;
			assert.equal(gzipStatus, 200);
			assert.equal(gzipHeaders["content-encoding"], "gzip");
			assert.match(String(gzipHeaders["content-type"]), /application\/javascript/);
			const unzipped = gunzipSync(Buffer.concat(gzipChunks)).toString("utf8");
			assert.ok(unzipped.length > 50_000 && unzipped.includes("JSZip"));
		}

		for (const d of disposers) d();
	} finally {
		delete process.env.MACCHIATO_DASHBOARD_AUTH_PATH;
		rmSync(dir, { recursive: true, force: true });
	}
}

console.log("smoke-webauth: ALL PASSED");
