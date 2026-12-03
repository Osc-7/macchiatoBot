#!/usr/bin/env node
/**
 * smoke-webauth.mjs — 验证 DSH 登录页插件（账号密码 + 6 位验证码 + Cookie 签发 + HTML 登录页拦截）。
 */
import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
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
  - username: osc7
    password: "p@ss#1" # inline comment
  - username: 'admin'
    password: 'pw2'
`;
	const parsed1 = parseDashboardAuthYaml(listYaml);
	assert.equal(parsed1.enabled, true);
	assert.equal(parsed1.authToken, "tok-secret-123");
	assert.deepEqual(parsed1.users, [
		{ username: "osc7", password: "p@ss#1" },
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
			`enabled: true\nusers:\n  - username: osc7\n    password: "my-strong-password"\n`,
			"utf8",
		);
		assert.equal(verifyPasswordLogin("osc7", "my-strong-password", { authPath: authFile }), "osc7");
		assert.equal(verifyPasswordLogin("osc7", "wrong-password", { authPath: authFile }), null);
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
			`enabled: true\nusers:\n  - username: osc7\n    password: "correct-horse"\n`,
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
			{ method: "GET", url: "/", headers: { host: "110.40.171.96" } },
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
			JSON.stringify({ mode: "password", username: "osc7", password: "correct-horse" }),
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
		loginReq.headers = { host: "110.40.171.96" };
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
		assert.match(setCookie, /dsh-auth-test=ok-110\.40\.171\.96/);

		/* Authenticated GET / with minted cookie -> returns true so DSH serves SPA index.html */
		const cookiePair = setCookie.split(";")[0];
		const allowedAfter = ctx.connection.authorizeIndex(
			{ method: "GET", url: "/", headers: { host: "110.40.171.96", cookie: cookiePair } },
			{ writeHead() {}, end() {} },
		);
		assert.equal(allowedAfter, true);

		/* ?token=... under /bot prefix rewrites redirect location "/" -> "/bot/" */
		let redirectHeaders = {};
		ctx.connection.authorizeIndex(
			{
				method: "GET",
				url: `/?token=${launchToken}`,
				headers: { host: "110.40.171.96", "x-forwarded-prefix": "/bot" },
			},
			{
				writeHead(_s, h) {
					redirectHeaders = h;
				},
				end() {},
			},
		);
		assert.equal(redirectHeaders.location, "/bot/");

		for (const d of disposers) d();
	} finally {
		delete process.env.MACCHIATO_DASHBOARD_AUTH_PATH;
		rmSync(dir, { recursive: true, force: true });
	}
}

console.log("smoke-webauth: ALL PASSED");
