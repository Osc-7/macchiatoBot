/**
 * ask_user 交互桥：把 mbot daemon 的 `feishu_ask_user_notify` 接到 DSH 原生 `userQuestions` 弹窗卡片。
 *
 * 链路：
 *   daemon `run_turn_stream` → 事件 `feishu_ask_user_notify {batch_id, payload}`
 *     → 本模块 `handleAskUser()` → `ctx.userQuestions.ask({agent, questions, signal})`
 *     → DSH 前端 `ui-user-questions` 接管输入框展示交互式选择题 + 自定义填写表单
 *     → 另开一条短命 IPC 连接发 `resolve_ask_user {batch_id, answers}` → 唤醒挂起的 `ask_user` 工具
 */
import { labConfig } from "./config.js";
import { MbotLink, authenticateDshChannel } from "./wire.js";

/** mbot 侧 ask_user 默认等 600 秒；留 5 秒余量优先主动回执。 */
const DEFAULT_TIMEOUT_MS = 595_000;

/** 不依赖插件级 inject，安全从 agent 上下文读取 `userQuestions` 服务。 */
export function userQuestionsServiceOf(agent) {
	const candidates = [agent?.ctx, agent?.loopCtx, agent?.ctx?.root];
	for (const ctx of candidates) {
		if (!ctx) continue;
		try {
			const direct = ctx.userQuestions;
			if (typeof direct?.ask === "function") return direct;
		} catch {
			/* 未注入，继续走 reflect */
		}
		try {
			const reflected = ctx.reflect?.get?.("userQuestions", false);
			if (typeof reflected?.ask === "function") return reflected;
		} catch {
			/* ignore */
		}
	}
	return null;
}

/** 将 daemon `ask_user` 的 payload.questions 映射为 DSH `AskUserQuestionItem[]`。 */
export function mapAskUserQuestions(payload) {
	const rawList = Array.isArray(payload?.questions) ? payload.questions : [];
	return rawList.map((item, idx) => {
		const id = String(item?.id || `q${idx + 1}`).trim() || `q${idx + 1}`;
		const question = String(item?.prompt || item?.question || "").trim() || `问题 ${idx + 1}`;
		const options = (Array.isArray(item?.options) ? item.options : [])
			.map((opt) => {
				if (typeof opt === "string") return { label: opt.trim() };
				if (opt && typeof opt === "object" && opt.label) {
					return {
						label: String(opt.label).trim(),
						...(opt.description ? { description: String(opt.description) } : {}),
					};
				}
				return null;
			})
			.filter((opt) => opt && opt.label.length > 0);
		return {
			id,
			question,
			...(options.length > 0 ? { options } : {}),
			multiSelect: false,
		};
	});
}

/** 将 DSH `AskUserQuestionAnswer` 映射回 daemon `resolve_ask_user` 所需的 `answers` 数组。 */
export function mapUserQuestionAnswers(payload, response, fallbackCustom = "(用户跳过此题)") {
	const rawList = Array.isArray(payload?.questions) ? payload.questions : [];
	const answerList = Array.isArray(response?.answers) ? response.answers : [];
	const byId = new Map();
	for (const ans of answerList) {
		const id = String(ans?.id ?? "").trim();
		if (id) byId.set(id, ans);
	}

	return rawList.map((item, idx) => {
		const qid = String(item?.id || `q${idx + 1}`).trim() || `q${idx + 1}`;
		const validOptions = new Set(
			(Array.isArray(item?.options) ? item.options : []).map((opt) =>
				typeof opt === "string" ? opt.trim() : String(opt?.label ?? "").trim(),
			),
		);
		const ans = byId.get(qid);
		const custom = String(ans?.custom ?? "").trim();
		const selectedList = Array.isArray(ans?.selected)
			? ans.selected.map((v) => String(v ?? "").trim()).filter(Boolean)
			: [];

		if (custom) {
			return { question_id: qid, custom_text: custom };
		}
		if (selectedList.length === 1 && validOptions.has(selectedList[0])) {
			return { question_id: qid, selected_option: selectedList[0] };
		}
		if (selectedList.length > 0) {
			return { question_id: qid, custom_text: selectedList.join("、") };
		}
		return { question_id: qid, custom_text: fallbackCustom };
	});
}

/** 处理一次 daemon `ask_user` 通知：弹窗收集用户作答并回执给 daemon。 */
export async function handleAskUser({
	agent,
	batchId,
	payload,
	signal,
	log = () => {},
	openLink,
}) {
	const bid = String(batchId ?? "").trim();
	if (!bid) {
		log("ask_user: 缺少 batch_id，忽略");
		return;
	}
	const questions = mapAskUserQuestions(payload);
	if (questions.length === 0) {
		log(`ask_user ${bid}: 题目为空，忽略`);
		return;
	}

	const config = labConfig();
	const payloadTimeout = Number(payload?.timeout_seconds ?? 0);
	const timeoutMs = payloadTimeout > 0 ? Math.max(5_000, payloadTimeout * 1000 - 5_000) : DEFAULT_TIMEOUT_MS;

	let answers = null;
	try {
		const service = userQuestionsServiceOf(agent);
		if (!service?.ask) {
			log(`ask_user ${bid}: 取不到 userQuestions 服务，按不可用回执`);
			answers = mapUserQuestionAnswers(payload, { answers: [] }, "(当前前端不支持交互式提问弹窗)");
		} else {
			const timeout = AbortSignal.timeout(timeoutMs);
			const merged = signal ? AbortSignal.any([signal, timeout]) : timeout;
			const response = await service.ask({
				agent,
				questions,
				signal: merged,
			});
			answers = mapUserQuestionAnswers(payload, response);
		}
	} catch (error) {
		if (signal?.aborted) {
			log(`ask_user ${bid}: 回合已取消`);
			return;
		}
		const code = String(error?.code ?? "");
		const reason =
			code === "ASK_CANCELLED" || code === "ASK_ABORTED"
				? "(用户取消了提问)"
				: `(提问弹窗未完成：${String(error?.message ?? error)})`;
		log(`ask_user ${bid}: ${reason}`);
		answers = mapUserQuestionAnswers(payload, { answers: [] }, reason);
	}

	if (!answers || signal?.aborted) return;

	let link;
	try {
		link = openLink ? await openLink(config.socket) : await MbotLink.open(config.socket, { timeoutMs: 5_000 });
		const clientId = `${config.owner || "dsh"}:ask-user`;
		await authenticateDshChannel(link, { clientId, config, timeoutMs: 10_000 });
		await link.request(
			"resolve_ask_user",
			{
				client_id: clientId,
				batch_id: bid,
				answers,
			},
			{ timeoutMs: 15_000 },
		);
		log(`ask_user ${bid}: 已回执 ${answers.length} 道题的作答`);
	} catch (error) {
		log(`ask_user ${bid}: 回执失败 —— ${String(error?.message ?? error)}`);
	} finally {
		link?.close();
	}
}
