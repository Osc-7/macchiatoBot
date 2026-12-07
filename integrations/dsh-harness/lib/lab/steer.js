/**
 * 插话发送（DSH `agent.steer`）→ daemon 当前回合。
 *
 * 原生 DSH 的插话进 `next-step` 收件箱，下一个 step 开头被 claim 后进模型上下文。
 * 但 mbot 的一整个 daemon 回合只在 `llm_request` 处切 step，而且 daemon 根本不看
 * 后续 step 的 `decision.messages`：插话只落进 DSH 会话，模型永远看不到。
 *
 * 这里在用户按「插话发送」的那一刻就把消息转给 daemon（`thread_steer`），
 * daemon 在下一次模型调用前把它并入上下文；随后 daemon 发出的 `llm_request`
 * 让 DSH 切到下一个 step，claim 到同一条消息并落库，前端顺序与模型看到的顺序一致。
 * daemon 拒收（回合正在收尾）时，消息会在当前 daemon 回合结束后作为新回合发出。
 */
import { MbotLink } from "./wire.js";
import { messageText, stripInjectedBlocks } from "./text.js";

/** agent → 正在跑 daemon 回合的 LabTurn（由 step 维护） */
const RUNNING = new WeakMap();
/** LabTurn → Map<message.id, Promise<boolean>> */
const FORWARDS = new WeakMap();
const PATCHED = new WeakSet();

function usable(lab) {
	return Boolean(lab && !lab.closed && !lab.finished);
}

/** step 拿到 LabTurn 后登记，插话转发据此找到 client/thread。 */
export function trackRunningLab(agent, lab) {
	if (agent && lab) RUNNING.set(agent, lab);
}

/** 当前回合仍在跑的 LabTurn；没有返回 null。 */
export function runningLab(agent, turn) {
	const lab = RUNNING.get(agent);
	if (!usable(lab)) return null;
	if (turn !== undefined && lab.turn !== turn) return null;
	return lab;
}

/**
 * 把一条插话转给 daemon（同一 LabTurn 内按 message.id 去重）。
 * @returns {Promise<boolean>} daemon 是否已并入当前回合
 */
export function forwardSteer(lab, message, { request } = {}) {
	let byId = FORWARDS.get(lab);
	if (!byId) {
		byId = new Map();
		FORWARDS.set(lab, byId);
	}
	const id = String(message?.id ?? "");
	if (id && byId.has(id)) return byId.get(id);
	const task = sendSteer(lab, message, request);
	if (id) byId.set(id, task);
	return task;
}

async function defaultRequest(lab, params) {
	const link = await MbotLink.open(lab.config.socket, { timeoutMs: 5_000 });
	try {
		return await link.request("thread_steer", params, { timeoutMs: 10_000 });
	} finally {
		link.close();
	}
}

async function sendSteer(lab, message, request = defaultRequest) {
	const text = stripInjectedBlocks(messageText(message)).trim();
	if (!text || !lab?.clientId || lab.config?.canned) return false;
	try {
		const result = await request(lab, {
			client_id: lab.clientId,
			text,
			...(lab.threadId ? { thread_id: lab.threadId } : {}),
		});
		const accepted = result?.accepted === true;
		lab.log?.(
			`插话${accepted ? "已并入当前回合" : `未并入（${result?.reason || "unknown"}），改为下一回合`}：${text.slice(0, 60)}`,
		);
		return accepted;
	} catch (error) {
		lab.log?.(`插话转发失败（改为下一回合）：${String(error?.message || error)}`);
		return false;
	}
}

/**
 * 在 agent 实例上包一层 `steer()`：先按原生逻辑进收件箱（前端显示「插话中」），
 * 再立刻转给正在跑的 daemon 回合。每个 agent 只装一次。
 */
export function installSteerForwarder(agent, { request } = {}) {
	if (!agent || PATCHED.has(agent) || typeof agent.steer !== "function") return;
	PATCHED.add(agent);
	const original = agent.steer.bind(agent);
	agent.steer = (message) => {
		original(message);
		const lab = runningLab(agent);
		if (lab) void forwardSteer(lab, message, { request });
	};
}

/**
 * 续步时处理 claim 到的插话：已被 daemon 接收的照常落库；
 * 被拒收的放回 `next-step`，等当前 daemon 回合说完后开新回合发出。
 * @returns {Promise<any[]>} 应在本 step 落库的消息
 */
export async function settleClaimedSteers(agent, lab, messages, { request } = {}) {
	const accepted = [];
	const rejected = [];
	for (const message of messages) {
		const ok = await forwardSteer(lab, message, { request });
		(ok ? accepted : rejected).push(message);
	}
	if (rejected.length > 0) {
		try {
			agent.inbox.splice("next-step", 0, 0, rejected);
		} catch (error) {
			lab.log?.(`插话放回收件箱失败：${String(error?.message || error)}`);
		}
	}
	return accepted;
}
