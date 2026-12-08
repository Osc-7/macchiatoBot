/**
 * 被 vendor 后的 `dsh-agent-loop` 调用的 `step()` 实现。
 *
 * 原生 step() 做两件事：调模型（流式）→ 跑工具（dsh-tools 调度器）。
 * 这里两件事都交给 mbot：
 *   - mbot 的 assistant_delta / reasoning_delta → 喂给 DSH 的
 *     `AssistantStreamAttempt`（前端的流式渲染、落库、token 统计全部照旧）
 *   - mbot 的 tool_call / tool_result trace → 直接落成 DSH 的
 *     `tool/call` / `tool/result` 会话事件（前端渲染成工具卡片）
 *
 * 一个 DSH step 对应 mbot 的一次模型调用（以 `llm_request` trace 为界），
 * 所以在同一回合里 step() 会返回 null 表示「还有下一步」。
 * turn/start、step/start、step/end、turn/end、取消、落盘都在 vendor 来的
 * `turn()` 里，不重复实现。
 */
import { LlmError, createAssistantMessage, createToolResultMessage } from "@deepseek-ai/dsh-llm";
import { LabTurn } from "./turn.js";
import { MbotError, abortError } from "./wire.js";
import { requestApproval } from "./approval.js";
import { handleAskUser } from "./ask-user.js";
import { extractAttachToolPaths, partitionReplyAttachments } from "./deliverables.js";
import { cancelAndSyncHead } from "./cancel.js";
import { triggerThreadSync } from "./sync-bus.js";

/** 跨 step 跟踪同一回合内成功执行的 `attach_*` 请求路径，供远程附件还原真实路径。 */
const turnAttachState = new WeakMap();

function getTurnAttachState(lab) {
	let state = turnAttachState.get(lab);
	if (!state) {
		state = { pending: new Map(), succeeded: [] };
		turnAttachState.set(lab, state);
	}
	return state;
}

/** 失败也要让前端收敛：把错误变成一次 abort，交给 DSH 的 turn/end 收尾。 */
function asError(error) {
	if (error instanceof LlmError) return error;
	if (error instanceof MbotError) return new LlmError(error.message, error.code, error.info ?? { message: error.message });
	return error;
}

/**
 * 一个 step。
 * @returns `null` = 本回合还有下一步；`{kind:"completed"}` = 回合说完了。
 */
export async function labStep(agent, decision, rt) {
	try {
		return await stepOnce(agent, decision, rt);
	} catch (error) {
		if (process.env.LAB_MBOT_DEBUG === "1") {
			process.stderr.write(`[lab-mbot] step failed: ${error?.stack || error}\n`);
		}
		throw error;
	}
}

async function stepOnce(agent, decision, rt) {
	if (agent.phase.kind !== "running") throw new Error(`agent "${agent.id}": step outside running phase`);
	const { turn, step, abort: { signal } } = agent.phase;
	signal.throwIfAborted();

	/* 用户输入先落库，和原生行为一致（历史里必须有这一条） */
	for (const message of decision.messages) {
		agent.session.append("user/message", message, { surfaceOp: "append" });
	}

	let lab;
	try {
		lab = await LabTurn.for(agent, turn, { signal, decision });
	} catch (error) {
		throw asError(error);
	}

	const makeAttempt = () =>
		new rt.AssistantStreamAttempt(
			agent.session.id,
			++agent.assistantAttemptCounter,
			() => ++agent.assistantStreamRevision,
			turn,
			step,
			(frame) => {
				agent.dispatch.emit("agent/assistant-stream", { frame });
			},
		);

	let live = makeAttempt();

	/*
	 * 正文必须比工具卡片先落库（前端顺序才是「正文 → 卡片」）。
	 * 但**时间戳**又必须在事件真正发生时落，否则 tool/call 与 tool/result 几乎同一时刻，
	 * 前端算出来的「工具调用用时」永远是 0 秒。
	 * 折中：一遇到工具事件就先把手里的正文落成 assistant/message，随后立刻落工具事件；
	 * 若同一 step 内后续还有并行 tool-call、notice 或 final 补发正文，重新开一条 live attempt。
	 */
	let settled = false;
	const settleAssistant = () => {
		if (settled) return;
		settled = true;
		const blocks = live.blocks();
		try {
			if (blocks.length > 0) {
				live.settle("assistant/message", () =>
					agent.session.append(
						"assistant/message",
						{
							turn,
							step,
							message: createAssistantMessage({ content: blocks, source: lab.source }),
							...(live.usage === undefined ? {} : { usage: live.usage }),
							stream: live.stream,
						},
						{ surfaceOp: "append" },
					).seq,
				);
			} else {
				live.settle("assistant/attempt", () =>
					agent.session.append("assistant/attempt", { turn, step, stream: live.stream }).seq,
				);
			}
		} catch (error) {
			if (!live.ended) live.abandon();
			throw error;
		}
	};

	const stream = {
		ensureOpen() {
			if (!settled) return false;
			live = makeAttempt();
			live.start();
			settled = false;
			return true;
		},
		resetForRetry() {
			if (settled) return false;
			if (!live.ended) live.abandon();
			live = makeAttempt();
			live.start();
			return true;
		},
		push(frame) {
			live.push(frame);
		},
	};

	/** 已落库的工具调用：callId → 事件 seq（result 要引用它）。 */
	const callSeqs = new Map();
	const tools = {
		appendCall(callId, name, args) {
			settleAssistant();
			const { seq } = agent.session.append("tool/call", {
				turn,
				step,
				callId,
				name,
				arguments: args ?? "",
			});
			callSeqs.set(callId, seq);
		},
		appendResult(item) {
			const message = createToolResultMessage({
				callId: item.callId,
				content: [{ type: "text", text: item.text || (item.ok ? "(无输出)" : "(失败，无输出)") }],
				isError: item.ok === false,
			});
			const callSeq = callSeqs.get(item.callId);
			agent.session.append(
				"tool/result",
				{
					turn,
					step,
					message,
					...(item.error && typeof item.error === "object" ? { error: item.error } : {}),
				},
				{
					surfaceOp: "append",
					...(callSeq === undefined ? {} : { sourceEventSeqs: [callSeq] }),
				},
			);
		},
		appendPresented(files) {
			if (!Array.isArray(files) || files.length === 0) return;
			agent.session.append("deliverables/presented", {
				turn,
				callId: `mbot-deliver-${turn}-${step}`,
				files,
			});
		},
		appendLlmRetry(item) {
			agent.session.append("llm/retry", {
				retryId: String(item.retryId || `mbot-retry-${turn}-${step}`),
				turn,
				step,
				provider: String(item.provider || lab.source.provider || "mbot"),
				mode: "normal",
				policyKey: "mbot-default",
				retry: Math.max(1, Number(item.retry) || 1),
				maxRetries: Math.max(1, Number(item.maxRetries) || 5),
				delayMs: Math.max(1, Number(item.delayMs) || 1000),
				failure: {
					code: String(item.code || "SERVER"),
					message: String(item.message || "模型请求临时失败，准备重试"),
				},
			});
		},
		appendLlmRetryStarted(item) {
			agent.session.append("llm/retry-started", {
				retryId: String(item.retryId || `mbot-retry-${turn}-${step}`),
				turn,
				step,
				retry: Math.max(1, Number(item.retry) || 1),
			});
		},
	};

	let started = false;
	let continueTurn = false;

	try {
		live.start();
		started = true;
		continueTurn = await pump({ lab, stream, tools, signal });
		signal.throwIfAborted();
	} catch (error) {
		if (!started) throw asError(error);
		if (settled) {
			if (signal.aborted || !lab.finished) await cancelAndSyncHead(lab);
			lab.close(String(error?.message ?? error));
			throw asError(error);
		}
		try {
			/*
			 * 失败（取消 / daemon 卡死 / 超时）也要给前端留下可读的东西：
			 * 有部分内容就落成 interrupted 的 assistant/message —— 否则只落 assistant/attempt，
			 * 前端刷新后那段文字会消失，用户也看不出这一轮其实是失败的。
			 */
			const content = live.interruptedBlocks();
			if (content.length > 0) {
				live.settle("assistant/message", () =>
					agent.session.append(
						"assistant/message",
						{
							turn,
							step,
							message: createAssistantMessage({ content, source: lab.source }),
							interrupted: true,
							stream: live.stream,
						},
						{ surfaceOp: "append" },
					).seq,
				);
			} else {
				live.settle("assistant/attempt", () =>
					agent.session.append("assistant/attempt", { turn, step, stream: live.stream }).seq,
				);
			}
		} catch (settlementError) {
			if (signal.aborted || !lab.finished) await cancelAndSyncHead(lab);
			lab.close(String(error?.message ?? error));
			throw new AggregateError([error, settlementError], "Assistant stream failed and its durable settlement was rejected", {
				cause: error,
			});
		}
		if (signal.aborted || !lab.finished) await cancelAndSyncHead(lab);
		lab.close(String(error?.message ?? error));
		throw asError(error);
	}

	try {
		settleAssistant();
	} catch (error) {
		if (!live.ended) live.abandon();
		lab.close(String(error?.message ?? error));
		throw error;
	}

	if (continueTurn) return null;
	lab.close("回合完成");
	return { kind: "completed" };
}

/**
 * 把 mbot 事件摊进当前 step：正文/思考进流，工具事件排队，遇到下一步的
 * `llm_request` 就停。返回 true 表示「后面还有步骤」。
 */
async function pump({ lab, stream, tools, signal }) {
	let nextIndex = 0;
	let reasoningIndex;
	let textIndex;
	let sawContent = false;
	let sawText = false;
	let toolSeq = 0;
	const calls = new Set();

	const ensureStream = () => {
		if (stream.ensureOpen()) {
			nextIndex = 0;
			reasoningIndex = undefined;
			textIndex = undefined;
		}
	};

	const openBlock = (blockType) => {
		ensureStream();
		const index = nextIndex++;
		stream.push({ type: "block-start", index, blockType });
		return index;
	};

	/* 权限审批与 ask_user 提问单独跑，不阻塞事件泵 */
	const pendingInteractions = new Set();
	const askPermission = (event) => {
		const task = requestApproval({
			agent: lab.agent,
			permissionId: event.permissionId,
			payload: event.payload,
			signal,
			log: (message) => lab.log?.(message),
		}).catch(() => {});
		pendingInteractions.add(task);
		task.finally(() => pendingInteractions.delete(task));
	};
	const askUserQuestions = (event) => {
		const task = handleAskUser({
			agent: lab.agent,
			batchId: event.batchId,
			payload: event.payload,
			signal,
			log: (message) => lab.log?.(message),
		}).catch(() => {});
		pendingInteractions.add(task);
		task.finally(() => pendingInteractions.delete(task));
	};

	while (true) {
		if (signal.aborted) throw abortError();
		const event = await lab.next();
		if (event === null) {
			throw new MbotError("daemon 的回合流没有收尾就结束了", { code: "MBOT_STREAM_CLOSED" });
		}
		switch (event.type) {
			case "llm-request": {
				if (sawContent) return true;
				break;
			}
			case "llm-retry": {
				tools.appendLlmRetry(event);
				if (sawContent) {
					stream.resetForRetry();
					nextIndex = 0;
					reasoningIndex = undefined;
					textIndex = undefined;
					sawContent = false;
					sawText = false;
				}
				break;
			}
			case "llm-retry-started": {
				tools.appendLlmRetryStarted(event);
				break;
			}
			case "reasoning": {
				sawContent = true;
				ensureStream();
				if (reasoningIndex === undefined) reasoningIndex = openBlock("reasoning");
				stream.push({ type: "reasoning-delta", index: reasoningIndex, text: event.text });
				break;
			}
			case "text": {
				sawContent = true;
				sawText = true;
				ensureStream();
				if (textIndex === undefined) textIndex = openBlock("text");
				stream.push({ type: "text-delta", index: textIndex, text: event.text });
				break;
			}
			case "tool-call": {
				sawContent = true;
				toolSeq += 1;
				const callId = event.callId || `mbot-call-${toolSeq}`;
				const index = openBlock("tool-call");
				calls.add(callId);
				stream.push({
					type: "tool-call-delta",
					index,
					id: callId,
					name: event.name,
					argumentsDelta: event.arguments,
				});
				const attachState = getTurnAttachState(lab);
				const attachPaths = extractAttachToolPaths(event.name, event.arguments);
				if (attachPaths.length > 0) attachState.pending.set(callId, attachPaths);
				tools.appendCall(callId, event.name, event.arguments);
				/* 工具之后通常是新一轮模型调用，正文/思考要重新开块 */
				textIndex = undefined;
				reasoningIndex = undefined;
				break;
			}
			case "tool-result": {
				sawContent = true;
				if (!calls.has(event.callId)) {
					/* 没有对应 call 的孤立结果：落库会被会话不变式拒绝，直接丢 */
					break;
				}
				calls.delete(event.callId);
				const attachState = getTurnAttachState(lab);
				const pendingPaths = attachState.pending.get(event.callId);
				if (pendingPaths) {
					attachState.pending.delete(event.callId);
					if (event.ok !== false) attachState.succeeded.push(...pendingPaths);
				}
				tools.appendResult({
					callId: event.callId,
					name: event.name,
					ok: event.ok,
					text: event.text,
					error: event.error,
				});
				if (event.name === "switch_workspace") {
					triggerThreadSync({ titleOnly: true, delayMs: 150 });
				}
				textIndex = undefined;
				reasoningIndex = undefined;
				break;
			}
			case "permission": {
				/* 不产生正文，只把审批请求派出去 */
				askPermission(event);
				break;
			}
			case "ask-user": {
				/* 不产生正文，弹出 DSH 原生提问卡片 */
				askUserQuestions(event);
				break;
			}
			case "notice": {
				/* 工作区切换之类的系统说明：当作一条独立正文，并立刻刷新侧栏动态 @<machine> 标签 */
				triggerThreadSync({ titleOnly: true, delayMs: 150 });
				sawContent = true;
				ensureStream();
				if (textIndex === undefined) textIndex = openBlock("text");
				stream.push({ type: "text-delta", index: textIndex, text: `${event.text}\n\n` });
				break;
			}
			case "final": {
				/*
				 * daemon 在「思考模式 + 工具」下走非流式请求，正文不会有 assistant_delta，
				 * 只在 final.result.output_text 里；这一步没流过正文时用它补上。
				 */
				const outputText = typeof event.result?.output_text === "string" ? event.result.output_text : "";
				ensureStream();
				if (!sawText && outputText.trim()) {
					if (textIndex === undefined) textIndex = openBlock("text");
					stream.push({ type: "text-delta", index: textIndex, text: outputText });
					sawText = true;
				}
				const replyAttachments = Array.isArray(event.result?.attachments) ? event.result.attachments : [];
				if (replyAttachments.length > 0) {
					const attachState = getTurnAttachState(lab);
					const { presented, fallbackLines } = partitionReplyAttachments(replyAttachments, {
						requestedPaths: attachState.succeeded,
					});
					if (fallbackLines.length > 0) {
						if (textIndex === undefined) textIndex = openBlock("text");
						const prefix = sawText ? "\n\n" : "";
						stream.push({
							type: "text-delta",
							index: textIndex,
							text: `${prefix}**附件链接：**\n${fallbackLines.join("\n")}`,
						});
						sawText = true;
					}
					if (presented.length > 0) {
						/* 确保存在 closing assistant/message，供 DSH turnTail 挂载交付卡片。 */
						if (!sawText) {
							if (textIndex === undefined) textIndex = openBlock("text");
							stream.push({
								type: "text-delta",
								index: textIndex,
								text: `已生成 ${presented.length} 个附件产物。`,
							});
							sawText = true;
						}
						/* 必须在 settleAssistant() 之前落库，满足 ui-deliverables 的 file.seq < owner.seq。 */
						tools.appendPresented(presented);
					}
				}
				if (lab.usage !== undefined) stream.push({ type: "usage", usage: lab.usage });
				stream.push({ type: "finish", reason: { kind: "stop" } });
				return false;
			}
			default:
				break;
		}
	}
}
