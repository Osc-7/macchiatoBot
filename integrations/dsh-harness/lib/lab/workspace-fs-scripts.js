/**
 * Cross-platform (macOS BSD + Linux GNU) `python3` scripts and safe path mapping
 * for DSH `workspaceFiles` over daemon `tool_exec(bash)`.
 *
 * Intentionally zero `@deepseek-ai/*` dependencies for standalone unit testing.
 */
import path from "node:path";

const posix = path.posix;

/** Safely wrap an arbitrary value inside POSIX shell single quotes. */
export function shellQuote(value) {
	return `'${String(value ?? "").replace(/'/g, `'\\''`)}'`;
}

function stripTrailingSlashes(raw) {
	const value = String(raw ?? "").trim();
	if (!value) return "";
	const trimmed = value.replace(/\/+$/, "");
	return trimmed || "/";
}

function isWithinRoot(candidate, root) {
	const normRoot = stripTrailingSlashes(root);
	const normCand = stripTrailingSlashes(candidate);
	if (normRoot === "/") return normCand.startsWith("/");
	return normCand === normRoot || normCand.startsWith(`${normRoot}/`);
}

function isHomeRelative(value) {
	return value === "~" || value.startsWith("~/");
}

function resolveHomeRelativePath(rawHomePath) {
	const text = String(rawHomePath ?? "").trim().replace(/\\/g, "/");
	if (text === "~" || text === "~/") return "~";
	const tail = text.slice(2);
	const parts = [];
	for (const seg of tail.split("/")) {
		if (!seg || seg === ".") continue;
		if (seg === "..") {
			if (parts.length === 0) {
				const err = new Error(`路径越界：${rawHomePath}`);
				err.code = "PATH_ESCAPE";
				throw err;
			}
			parts.pop();
		} else {
			parts.push(seg);
		}
	}
	return parts.length === 0 ? "~" : `~/${parts.join("/")}`;
}

/**
 * Map a DSH frontend path (which may be empty, relative, `~/...`, prefixed with
 * the DSH session's dummy local `workspaceRoot` like `/home/ubuntu/...`, or
 * already an explicit absolute target path like `/Users/alice/...`) to the real
 * path on the target workspace (local Principal home or remote worker root).
 *
 * Throws an `Error` with `code = "PATH_ESCAPE"` when a relative, `~/...`, or
 * `workspaceRoot`-prefixed path tries to escape above its root via `..`.
 */
export function resolveWorkspaceTargetPath({ requestedPath, workspaceRoot = "", targetRoot }) {
	const root = stripTrailingSlashes(targetRoot);
	if (!root || !root.startsWith("/")) {
		throw new Error(`Invalid targetRoot: ${String(targetRoot)}`);
	}
	const localRoot = stripTrailingSlashes(workspaceRoot);
	const raw = String(requestedPath ?? "").trim();
	if (!raw || raw === ".") return root;

	/* Home-relative path (`~` / `~/...`) → expanded on target host via `os.path.expanduser`. */
	if (isHomeRelative(raw)) {
		return resolveHomeRelativePath(raw);
	}

	/* Relative path → strictly confined inside `targetRoot`. */
	if (!raw.startsWith("/")) {
		const joined = posix.resolve(root, raw);
		if (!isWithinRoot(joined, root)) {
			const err = new Error(`路径越界：${raw}`);
			err.code = "PATH_ESCAPE";
			throw err;
		}
		return joined;
	}

	const normalized = posix.normalize(raw);
	/* Already rooted inside `targetRoot` (e.g. clicking a real absolute path in chat). */
	if (localRoot !== root && isWithinRoot(normalized, root)) {
		return stripTrailingSlashes(normalized);
	}

	/* Prefixed with DSH's dummy local workspace root (e.g. `/home/ubuntu/sub/a.py` or `/home/ubuntu/~/.macchiato/a.md`). */
	if (localRoot && localRoot !== "/" && isWithinRoot(raw, localRoot)) {
		const suffix = raw.slice(localRoot.length).replace(/^\/+/, "");
		if (isHomeRelative(suffix)) {
			return resolveHomeRelativePath(suffix);
		}
		const joined = suffix ? posix.resolve(root, suffix) : root;
		if (!isWithinRoot(joined, root)) {
			const err = new Error(`路径越界：${raw}`);
			err.code = "PATH_ESCAPE";
			throw err;
		}
		return joined;
	}

	/* Explicit absolute path outside both roots (e.g. `/tmp/macchiato/...` chat citation). */
	return stripTrailingSlashes(normalized);
}

/**
 * Compute the relative display path returned by `workspaceFiles.list()` for the
 * DSH sidebar tree (`""` at root, `"sub/dir"` inside a subdirectory).
 */
export function computeListRelativePath({ requestedPath, workspaceRoot = "", targetRoot }) {
	const target = resolveWorkspaceTargetPath({ requestedPath, workspaceRoot, targetRoot });
	const root = stripTrailingSlashes(targetRoot);
	if (isWithinRoot(target, root)) {
		if (target === root) return "";
		return root === "/" ? target.replace(/^\/+/, "") : target.slice(root.length + 1);
	}
	return target.replace(/^\/+/, "");
}

/** Resolve a relative asset path next to a document (e.g. Markdown image via `readRelated`). */
export function resolveRelatedTargetPath({ baseFilePath, relativePath, workspaceRoot = "", targetRoot }) {
	const resolvedBase = resolveWorkspaceTargetPath({
		requestedPath: baseFilePath,
		workspaceRoot,
		targetRoot,
	});
	const rel = String(relativePath ?? "").trim();
	if (!rel) return resolvedBase;
	if (isHomeRelative(rel)) return resolveHomeRelativePath(rel);
	if (isHomeRelative(resolvedBase)) {
		if (rel.startsWith("/")) return stripTrailingSlashes(posix.normalize(rel));
		const baseSub = resolvedBase === "~" ? "" : resolvedBase.slice(2);
		const baseDir = baseSub ? posix.dirname(baseSub) : "";
		const prefix = baseDir && baseDir !== "." ? `${baseDir}/` : "";
		return resolveHomeRelativePath(`~/${prefix}${rel}`);
	}
	const dir = posix.dirname(resolvedBase);
	return posix.resolve(dir, rel);
}

/** Wrap a Python snippet so it works on both macOS and Linux using `python3` (fallback `python`). */
function wrapPython(code, args = []) {
	const quotedArgs = args.map((item) => shellQuote(item)).join(" ");
	const suffix = quotedArgs ? ` ${quotedArgs}` : "";
	return (
		`PY=$(command -v python3 || command -v python || true); ` +
		`[ -n "$PY" ] || { printf '{"ok":false,"code":"no_python"}\\n'; exit 0; }; ` +
		`"$PY" -c ${shellQuote(code)}${suffix}`
	);
}

/** Resolve the session's real default workspace root (`~` expanded to absolute canonical path). */
export function buildProbeRootScript() {
	const code =
		"import json,os\n" +
		"p=os.path.realpath(os.path.expanduser('~'))\n" +
		"if not os.path.isdir(p): p=os.path.realpath(os.getcwd())\n" +
		"print(json.dumps({'ok':True,'root':p},ensure_ascii=False))\n";
	return wrapPython(code);
}

/** List direct children of `targetPath` (dirs first, then case-insensitive name), macOS + Linux safe. */
export function buildListScript(targetPath, maxEntries = 2000) {
	const cap = Math.max(1, Math.min(10_000, Math.floor(Number(maxEntries) || 2000)));
	const code =
		"import json,os,sys\n" +
		"d=os.path.expanduser(sys.argv[1]); cap=int(sys.argv[2])\n" +
		"if not os.path.exists(d):\n" +
		" print(json.dumps({'ok':False,'code':'not_found','path':d},ensure_ascii=False)); sys.exit(0)\n" +
		"if not os.path.isdir(d):\n" +
		" print(json.dumps({'ok':False,'code':'not_dir','path':d},ensure_ascii=False)); sys.exit(0)\n" +
		"rows=[]\n" +
		"try:\n" +
		" with os.scandir(d) as it:\n" +
		"  for e in it:\n" +
		"   try:\n" +
		"    st=os.stat(e.path)\n" +
		"    if os.path.isdir(e.path): rows.append((0,e.name.lower(),{'name':e.name,'type':'directory'}))\n" +
		"    elif os.path.isfile(e.path): rows.append((1,e.name.lower(),{'name':e.name,'type':'file','size':int(st.st_size)}))\n" +
		"    else: rows.append((2,e.name.lower(),{'name':e.name,'type':'other'}))\n" +
		"   except OSError:\n" +
		"    rows.append((2,e.name.lower(),{'name':e.name,'type':'other'}))\n" +
		"except PermissionError:\n" +
		" print(json.dumps({'ok':False,'code':'forbidden','path':d},ensure_ascii=False)); sys.exit(0)\n" +
		"rows.sort(key=lambda x:(x[0],x[1]))\n" +
		"trunc=len(rows)>cap\n" +
		"print(json.dumps({'ok':True,'path':os.path.realpath(d),'entries':[r[2] for r in rows[:cap]],'truncated':trunc},ensure_ascii=False))\n";
	return wrapPython(code, [targetPath, String(cap)]);
}

/** Read a 1-based line window from a UTF-8 text file, checking NUL bytes and `maxBytes`. */
export function buildReadScript(targetPath, offset = 1, limit = 5000, maxBytes = 2 * 1024 * 1024) {
	const start = Math.max(1, Math.floor(Number(offset) || 1));
	const lim = Math.max(1, Math.floor(Number(limit) || 5000));
	const byteCap = Math.max(1024, Math.floor(Number(maxBytes) || 2 * 1024 * 1024));
	const code =
		"import base64,json,os,sys\n" +
		"p=os.path.expanduser(sys.argv[1]); s=int(sys.argv[2]); lim=int(sys.argv[3]); cap=int(sys.argv[4])\n" +
		"if not os.path.exists(p):\n" +
		" print(json.dumps({'ok':False,'code':'not_found','path':p})); sys.exit(0)\n" +
		"if not os.path.isfile(p):\n" +
		" print(json.dumps({'ok':False,'code':'not_file','path':p})); sys.exit(0)\n" +
		"try:\n" +
		" st=os.stat(p); e=s+lim-1; buf=[]; tot=0; kept=0; bytes_acc=0\n" +
		" with open(p,'rb') as f:\n" +
		"  head=f.read(8192)\n" +
		"  if b'\\x00' in head:\n" +
		"   print(json.dumps({'ok':False,'code':'not_text','path':p})); sys.exit(0)\n" +
		"  f.seek(0)\n" +
		"  for idx,line in enumerate(f,1):\n" +
		"   tot=idx\n" +
		"   if s<=idx<=e:\n" +
		"    if b'\\x00' in line:\n" +
		"     print(json.dumps({'ok':False,'code':'not_text','path':p})); sys.exit(0)\n" +
		"    bytes_acc+=len(line)\n" +
		"    if bytes_acc>cap:\n" +
		"     print(json.dumps({'ok':False,'code':'too_large','path':p,'limit':cap})); sys.exit(0)\n" +
		"    buf.append(line); kept+=1\n" +
		"except PermissionError:\n" +
		" print(json.dumps({'ok':False,'code':'forbidden','path':p})); sys.exit(0)\n" +
		"raw=b''.join(buf)\n" +
		"if raw.endswith(b'\\n'): raw=raw[:-1]\n" +
		"print(json.dumps({'ok':True,'absolutePath':p,'size':int(st.st_size),'mtime':int(st.st_mtime),'totalLines':tot,'lines':kept,'eof':(tot==0 or s+max(kept,1)-1>=tot),'textB64':base64.b64encode(raw).decode('ascii')}))\n";
	return wrapPython(code, [targetPath, String(start), String(lim), String(byteCap)]);
}

/** Read a raw byte window from a regular file, returned as base64. */
export function buildReadBytesScript(targetPath, offset = 0, length = 2 * 1024 * 1024) {
	const start = Math.max(0, Math.floor(Number(offset) || 0));
	const len = Math.max(0, Math.floor(Number(length) || 2 * 1024 * 1024));
	const code =
		"import base64,json,os,sys\n" +
		"p=os.path.expanduser(sys.argv[1]); off=int(sys.argv[2]); n=int(sys.argv[3])\n" +
		"if not os.path.exists(p):\n" +
		" print(json.dumps({'ok':False,'code':'not_found','path':p})); sys.exit(0)\n" +
		"if not os.path.isfile(p):\n" +
		" print(json.dumps({'ok':False,'code':'not_file','path':p})); sys.exit(0)\n" +
		"try:\n" +
		" st=os.stat(p); size=int(st.st_size)\n" +
		" with open(p,'rb') as f:\n" +
		"  f.seek(off); chunk=f.read(n)\n" +
		"except PermissionError:\n" +
		" print(json.dumps({'ok':False,'code':'forbidden','path':p})); sys.exit(0)\n" +
		"print(json.dumps({'ok':True,'absolutePath':p,'size':size,'mtime':int(st.st_mtime),'offset':off,'data':base64.b64encode(chunk).decode('ascii'),'eof':off+len(chunk)>=size}))\n";
	return wrapPython(code, [targetPath, String(start), String(len)]);
}

/** Read an entire regular file as base64, checking `st_size <= maxFileBytes` BEFORE reading. */
export function buildReadAllScript(targetPath, maxFileBytes = 32 * 1024 * 1024) {
	const cap = Math.max(1024, Math.floor(Number(maxFileBytes) || 32 * 1024 * 1024));
	const code =
		"import base64,json,os,sys\n" +
		"p=os.path.expanduser(sys.argv[1]); cap=int(sys.argv[2])\n" +
		"if not os.path.exists(p):\n" +
		" print(json.dumps({'ok':False,'code':'not_found','path':p})); sys.exit(0)\n" +
		"if not os.path.isfile(p):\n" +
		" print(json.dumps({'ok':False,'code':'not_file','path':p})); sys.exit(0)\n" +
		"try:\n" +
		" st=os.stat(p); size=int(st.st_size)\n" +
		" if size>cap:\n" +
		"  print(json.dumps({'ok':False,'code':'too_large','path':p,'size':size,'limit':cap})); sys.exit(0)\n" +
		" with open(p,'rb') as f:\n" +
		"  raw=f.read(cap+1)\n" +
		" if len(raw)>cap:\n" +
		"  print(json.dumps({'ok':False,'code':'too_large','path':p,'size':len(raw),'limit':cap})); sys.exit(0)\n" +
		"except PermissionError:\n" +
		" print(json.dumps({'ok':False,'code':'forbidden','path':p})); sys.exit(0)\n" +
		"print(json.dumps({'ok':True,'absolutePath':p,'size':size,'mtime':int(st.st_mtime),'data':base64.b64encode(raw).decode('ascii')}))\n";
	return wrapPython(code, [targetPath, String(cap)]);
}

/** Stat a path, treating missing entries and broken symlinks as `{ ok: false, code: "missing" }`. */
export function buildStatScript(targetPath) {
	const code =
		"import json,os,sys\n" +
		"p=os.path.expanduser(sys.argv[1])\n" +
		"try:\n" +
		" st=os.stat(p)\n" +
		"except OSError:\n" +
		" print(json.dumps({'ok':False,'code':'missing'})); sys.exit(0)\n" +
		"print(json.dumps({'ok':True,'absolutePath':p,'size':int(st.st_size),'mtime':int(st.st_mtime)}))\n";
	return wrapPython(code, [targetPath]);
}

/**
 * Suffix search inside a workspace: find files whose absolute path ends with `suffix`
 * (e.g. `serving/dynamic/coordinator/offload_controller.py`).
 *
 * Fast paths: `fd` (parallel, honours .gitignore) → `git ls-files` of nearby repos →
 * pruned os.walk. Hard time budget; returns absolute paths (`matches`).
 */
export function buildFindScript(searchRoot, suffix, maxDepth = 8, budgetMs = 5000, maxMatches = 20) {
	const depth = Math.max(1, Math.min(32, Math.floor(Number(maxDepth) || 8)));
	const budget = Math.max(50, Math.floor(Number(budgetMs) || 5000));
	const cap = Math.max(1, Math.min(100, Math.floor(Number(maxMatches) || 20)));
	const code =
		"import json, os, shutil, subprocess, sys, time\n" +
		"root = os.path.abspath(os.path.expanduser(sys.argv[1]))\n" +
		"suffix = sys.argv[2].replace('\\\\', '/').strip('/')\n" +
		"max_depth = int(sys.argv[3]); budget = float(sys.argv[4]) / 1000.0; cap = int(sys.argv[5])\n" +
		"deadline = time.monotonic() + budget\n" +
		"matches = []; seen = set()\n" +
		"def accept(path):\n" +
		"    ap = os.path.abspath(path).replace('\\\\', '/')\n" +
		"    if ap in seen or not (ap == suffix or ap.endswith('/' + suffix)): return False\n" +
		"    seen.add(ap); matches.append(ap)\n" +
		"    return len(matches) >= cap\n" +
		"if not os.path.exists(root):\n" +
		"    print(json.dumps({'ok': False, 'code': 'not_found', 'root': root})); sys.exit(0)\n" +
		"if not os.path.isdir(root):\n" +
		"    print(json.dumps({'ok': False, 'code': 'not_dir', 'root': root})); sys.exit(0)\n" +
		"base = suffix.rsplit('/', 1)[-1]\n" +
		"timed_out = False\n" +
		"fd = shutil.which('fd') or shutil.which('fdfind')\n" +
		"if fd and base:\n" +
		"    try:\n" +
		"        out = subprocess.run([fd, '-t', 'f', '-d', str(max_depth), '-0', '-F', '--color', 'never', base, root], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=max(0.2, deadline - time.monotonic())).stdout\n" +
		"        for raw in out.split(b'\\x00'):\n" +
		"            if raw and accept(raw.decode('utf-8', 'replace')): break\n" +
		"    except subprocess.TimeoutExpired:\n" +
		"        timed_out = True\n" +
		"    except Exception:\n" +
		"        pass\n" +
		"if not matches and time.monotonic() < deadline:\n" +
		"    git = shutil.which('git')\n" +
		"    if git:\n" +
		"        repos = []\n" +
		"        for dirpath, dirnames, filenames in os.walk(root):\n" +
		"            rel = os.path.relpath(dirpath, root)\n" +
		"            depth_now = 0 if rel == '.' else rel.count(os.sep) + 1\n" +
		"            if '.git' in dirnames or '.git' in filenames: repos.append(dirpath)\n" +
		"            if depth_now >= 3:\n" +
		"                dirnames[:] = []\n" +
		"            else:\n" +
		"                dirnames[:] = [d for d in dirnames if d not in ('.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__')]\n" +
		"            if time.monotonic() >= deadline:\n" +
		"                timed_out = True; break\n" +
		"        for repo in repos:\n" +
		"            if time.monotonic() >= deadline or len(matches) >= cap:\n" +
		"                if time.monotonic() >= deadline: timed_out = True\n" +
		"                break\n" +
		"            try:\n" +
		"                out = subprocess.run([git, '-C', repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=max(0.2, deadline - time.monotonic())).stdout\n" +
		"            except Exception:\n" +
		"                continue\n" +
		"            for raw in out.split(b'\\x00'):\n" +
		"                if raw and accept(os.path.join(repo, raw.decode('utf-8', 'replace'))): break\n" +
		"if not matches and time.monotonic() < deadline:\n" +
		"    skip = {'.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__', '.cache', '.mypy_cache', '.pytest_cache', '.ruff_cache'}\n" +
		"    for dirpath, dirnames, filenames in os.walk(root):\n" +
		"        if time.monotonic() >= deadline:\n" +
		"            timed_out = True; break\n" +
		"        rel = os.path.relpath(dirpath, root)\n" +
		"        depth_now = 0 if rel == '.' else rel.count(os.sep) + 1\n" +
		"        if depth_now >= max_depth:\n" +
		"            dirnames[:] = []\n" +
		"        else:\n" +
		"            dirnames[:] = [d for d in dirnames if d not in skip]\n" +
		"        for name in filenames:\n" +
		"            if accept(os.path.join(dirpath, name)): break\n" +
		"        if len(matches) >= cap: break\n" +
		"print(json.dumps({'ok': True, 'root': root, 'matches': matches, 'truncated': len(matches) >= cap, 'timed_out': timed_out}, ensure_ascii=False))\n";
	return wrapPython(code, [searchRoot, String(suffix), String(depth), String(budget), String(cap)]);
}

/** Parse the last valid JSON object printed on stdout (tolerant of stray shell preamble lines). */
export function parseJsonResult(stdout) {
	const lines = String(stdout ?? "")
		.split(/\r?\n/)
		.map((line) => line.trim())
		.filter(Boolean);
	for (let i = lines.length - 1; i >= 0; i -= 1) {
		if (!lines[i].startsWith("{")) continue;
		try {
			const parsed = JSON.parse(lines[i]);
			if (parsed && typeof parsed === "object") return parsed;
		} catch {
			/* try earlier line */
		}
	}
	throw new Error(`工作区命令未返回有效 JSON：${String(stdout ?? "").slice(0, 160)}`);
}

/**
 * 纯函数：合并 `lab-mbot-threads.json`、未过期的 `WORKSPACE_CACHE` 与本地 `/machine` 绑定，
 * 按 `activePrincipal` 严格隔离，返回 `{ [sessionId]: { mode, login, root, online } }`。
 */
export function collectSessionWorkspaces({
	pinned = {},
	activePrincipal = "",
	cache = null,
	ttlMs = 30_000,
	bindings = {},
	resolveBinding = null,
	nowMs = Date.now(),
} = {}) {
	const out = {};
	const principal = String(activePrincipal || "").trim();
	if (pinned && typeof pinned === "object") {
		for (const [sid, entry] of Object.entries(pinned)) {
			if (!sid || !entry || typeof entry !== "object") continue;
			const ownerRef = String(entry.ownerRef || "").trim();
			if (principal && ownerRef && ownerRef !== principal) continue;
			const login = String(entry.lastRemoteLogin || "").trim();
			const root = String(entry.lastRemotePath || "").trim();
			const isMain = Boolean(entry.isMain);
			const threadId = String(entry.threadId || "").trim();
			out[sid] = login
				? { mode: "remote", login, root, online: null, isMain, threadId }
				: { mode: "local", login: "", root: "", online: true, isMain, threadId };
		}
	}
	if (cache && typeof cache.entries === "function") {
		for (const [sid, hit] of cache.entries()) {
			if (!hit || nowMs - hit.at >= ttlMs || !hit.value) continue;
			if (!(sid in out) && principal) continue;
			const v = hit.value;
			const prev = out[sid];
			const isMain = Boolean(prev?.isMain);
			const threadId = String(prev?.threadId || "");
			if (v.mode === "remote" && v.login) {
				out[sid] = {
					mode: "remote",
					login: String(v.login),
					root: String(v.root || prev?.root || ""),
					online: v.online !== false,
					isMain,
					threadId,
				};
			} else if (v.mode === "local") {
				out[sid] = {
					mode: "local",
					login: "",
					root: String(v.root || ""),
					online: true,
					isMain,
					threadId,
				};
			}
		}
	}
	if (bindings && typeof bindings === "object" && typeof resolveBinding === "function") {
		for (const sid of Object.keys(bindings)) {
			if (!sid) continue;
			try {
				const selection = resolveBinding(sid);
				if (selection?.login) {
					const login = String(selection.login).trim();
					if (!login) continue;
					const prev = out[sid];
					out[sid] = {
						mode: "remote",
						login,
						root: String(selection.root || "~"),
						online: prev?.login === login ? prev.online : null,
						isMain: Boolean(prev?.isMain),
						threadId: String(prev?.threadId || ""),
					};
				}
			} catch {
				/* ignore malformed local binding */
			}
		}
	}
	return out;
}
