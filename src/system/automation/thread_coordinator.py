"""Serialize commits for one Thread and keep inbox writes off the turn sequence."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from agent_core.thread.models import (
    NewEvent,
    ThreadCheckpoint,
    ThreadConflict,
    TurnInput,
    TurnRecord,
    TurnStatus,
)
from agent_core.thread.store import ThreadStore

logger = logging.getLogger(__name__)

Runner = Callable[[TurnRecord, int], Awaitable["CommitPayload"]]
WakeRunnerFactory = Callable[[ThreadStore, str], Runner]


@dataclass
class CommitPayload:
    events: list[NewEvent]
    checkpoint: ThreadCheckpoint
    consumed_inbox_ids: list[int] = field(default_factory=list)
    output_text: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    result_metadata: dict[str, Any] = field(default_factory=dict)
    status: TurnStatus = "committed"
    error: str | None = None
    original_error: BaseException | None = None


class ThreadCoordinator:
    """Single-writer per-Thread queue. Different threads run concurrently.

    Every write to a Thread's turn/event log — both user turns and inbox-wake
    system turns — MUST flow through this coordinator so ``commit_turn()`` and
    subsequent ``base_seq`` reads are strictly ordered.
    """

    def __init__(
        self,
        *,
        idle_seconds: float = 600.0,
        submit_timeout_seconds: float | None = 3600.0,
        wake_runner_factory: WakeRunnerFactory | None = None,
    ) -> None:
        self._idle_seconds = idle_seconds
        self._submit_timeout_seconds = submit_timeout_seconds
        self._wake_runner_factory = wake_runner_factory
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: dict[str, asyncio.Queue] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._running_done_events: dict[str, asyncio.Event] = {}
        self._running: dict[str, TurnRecord] = {}
        self._running_tasks: dict[str, tuple[int, asyncio.Task[CommitPayload]]] = {}
        self._cancelled_turns: set[tuple[str, int]] = set()
        self._timed_out_turns: set[tuple[str, int]] = set()
        self._wake_scheduled: set[str] = set()
        self._ask_user_route: dict[str, str] = {}

    def set_wake_runner_factory(
        self,
        factory: WakeRunnerFactory | None,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._wake_runner_factory = factory
        if loop is not None:
            self._loop = loop
        else:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

    def has_wake_runner(self) -> bool:
        if self._wake_runner_factory is None:
            return False
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return self._loop is not None and not self._loop.is_closed()

    def queued_count(self, thread_id: str) -> int:
        queue = self._queues.get(thread_id)
        return 0 if queue is None else queue.qsize()

    def is_running(self, thread_id: str) -> bool:
        return thread_id in self._running

    def note_ask_user(self, thread_id: str, endpoint_id: str) -> None:
        self._ask_user_route[thread_id] = endpoint_id

    def ask_user_route(self, thread_id: str) -> str | None:
        return self._ask_user_route.get(thread_id)

    async def submit(
        self,
        store: ThreadStore,
        thread_id: str,
        turn_input: TurnInput,
        runner: Runner,
        *,
        kind: str = "user",
        channel_id: str | None = None,
        endpoint_id: str | None = None,
        author_ref: str | None = None,
        timeout_seconds: float | None = None,
    ) -> int:
        record = store.enqueue_turn(
            thread_id,
            turn_input,
            kind=kind,
            channel_id=channel_id,
            endpoint_id=endpoint_id,
            author_ref=author_ref,
        )
        return await self._enqueue_and_await(
            store,
            record,
            runner,
            timeout_seconds=timeout_seconds,
            is_wake=(kind == "system" and bool(turn_input.metadata.get("inbox_wake"))),
        )

    async def resume_pending(
        self,
        store: ThreadStore,
        record: TurnRecord,
        runner: Runner,
        *,
        timeout_seconds: float | None = None,
        is_wake: bool = False,
    ) -> int:
        """Run a pending turn left by the previous process. Does not enqueue another.

        Interrupted turns are not replayed. Their tool journal is not a safe
        transcript until every call has a stored result.
        """
        if getattr(record, "status", "pending") != "pending":
            raise ThreadConflict(f"不会自动重放 turn 状态 {record.status}")
        return await self._enqueue_and_await(
            store, record, runner, timeout_seconds=timeout_seconds, is_wake=is_wake
        )

    async def _enqueue_and_await(
        self,
        store: ThreadStore,
        record: TurnRecord,
        runner: Runner,
        *,
        timeout_seconds: float | None,
        is_wake: bool,
    ) -> int:
        loop = asyncio.get_running_loop()
        self._loop = loop
        future: asyncio.Future[int] = loop.create_future()
        queue = self._queue(record.thread_id)
        await queue.put((store, record, runner, future, is_wake))
        self._ensure_worker(record.thread_id, queue)
        effective_timeout = (
            self._submit_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        if effective_timeout is None:
            return await future
        try:
            return await asyncio.wait_for(
                asyncio.shield(future), timeout=effective_timeout
            )
        except asyncio.TimeoutError:
            if future.done():
                return future.result()
            await self._cancel_timed_out_turn(store, record.thread_id, record.turn_id)
            raise

    async def _cancel_timed_out_turn(
        self, store: ThreadStore, thread_id: str, turn_id: int
    ) -> None:
        """Cancel a timed-out turn cleanly before surfacing TimeoutError.

        Never leaves the old runner alive to race future commits, and never
        appends a failure inbox note while the runner is still executing.
        """
        key = (thread_id, turn_id)
        already_cancelling = (
            key in self._cancelled_turns or key in self._timed_out_turns
        )
        self._timed_out_turns.add(key)
        running = self._running_tasks.get(thread_id)
        if running is not None and running[0] == turn_id:
            runner_task = running[1]
            if not already_cancelling and not runner_task.done():
                runner_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(runner_task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            # _worker handles _fail_turn on CancelledError; yield once so it can
            # finish marking the turn failed before we return.
            await asyncio.sleep(0)
        else:
            # Turn has not been picked up by _worker yet: mark cancelled so
            # _worker skips it when dequeued, and record failure once now.
            self._cancelled_turns.add(key)
            self._fail_turn(store, thread_id, turn_id, "turn timeout")

    async def cancel_running_turn(
        self, thread_id: str, *, wait_timeout: float = 12.0
    ) -> bool:
        """Cancel the currently running turn on ``thread_id`` and wait until commit/cleanup settles."""
        tid = (thread_id or "").strip()
        if not tid:
            return False
        running = self._running_tasks.get(tid)
        if running is None:
            return False
        turn_id, runner_task = running
        done_event = self._running_done_events.get(tid)
        key = (tid, turn_id)
        already_cancelling = (
            key in self._cancelled_turns or key in self._timed_out_turns
        )
        self._cancelled_turns.add(key)
        if not already_cancelling and not runner_task.done():
            runner_task.cancel()
        try:
            if done_event is not None:
                await asyncio.wait_for(done_event.wait(), timeout=wait_timeout)
            else:
                await asyncio.wait_for(asyncio.shield(runner_task), timeout=wait_timeout)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
        await asyncio.sleep(0)
        return True

    async def post_event(
        self,
        store: ThreadStore,
        thread_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        wake: bool,
        dedupe_key: str | None = None,
        wake_runner: Runner | None = None,
    ) -> int | None:
        inbox_id = store.append_inbox(
            thread_id, kind, payload, wake=wake, dedupe_key=dedupe_key
        )
        idle = not self.is_running(thread_id) and self.queued_count(thread_id) == 0
        if wake and idle:
            effective_runner = wake_runner
            if effective_runner is None and self._wake_runner_factory is not None:
                effective_runner = self._wake_runner_factory(store, thread_id)
            if effective_runner is not None:
                await self.submit(
                    store,
                    thread_id,
                    TurnInput(
                        text="",
                        metadata={"inbox_kind": kind, "inbox_wake": True},
                    ),
                    effective_runner,
                    kind="system",
                )
        return inbox_id

    def schedule_inbox_wake(
        self,
        store: ThreadStore,
        thread_id: str,
        *,
        wake_runner: Runner | None = None,
    ) -> bool:
        """Schedule a serialized inbox-wake system turn (thread-safe).

        - If the Thread is currently busy (running or has queued turns), returns
          True without enqueueing now; ``_worker`` checks pending wakeable inbox
          strictly *after* ``commit_turn()`` completes.
        - If the Thread is idle, enqueues a single wake turn onto the Thread's
          coordinator queue.
        """
        if not self._has_wakeable_inbox(store, thread_id):
            return False
        if wake_runner is None and self._wake_runner_factory is None:
            return False
        if self.is_running(thread_id) or self.queued_count(thread_id) > 0:
            # Busy: _worker's post-commit finally will drain this inbox cleanly.
            return True

        try:
            running_loop = asyncio.get_running_loop()
            self._loop = running_loop
            return self._enqueue_wake_on_loop(store, thread_id, wake_runner=wake_runner)
        except RuntimeError:
            loop = self._loop
            if loop is None or loop.is_closed():
                return False
            try:
                loop.call_soon_threadsafe(
                    self._enqueue_wake_on_loop, store, thread_id, wake_runner
                )
            except RuntimeError:
                return False
            return True

    def _enqueue_wake_on_loop(
        self,
        store: ThreadStore,
        thread_id: str,
        wake_runner: Runner | None = None,
    ) -> bool:
        if thread_id in self._wake_scheduled:
            return True
        if self.is_running(thread_id) or self.queued_count(thread_id) > 0:
            return True
        if not self._has_wakeable_inbox(store, thread_id):
            return False
        runner = wake_runner
        if runner is None and self._wake_runner_factory is not None:
            runner = self._wake_runner_factory(store, thread_id)
        if runner is None:
            return False
        from system.automation.thread_session import INBOX_WAKE_CUE

        try:
            record = store.enqueue_turn(
                thread_id,
                TurnInput(
                    text=INBOX_WAKE_CUE,
                    metadata={"inbox_wake": True},
                ),
                kind="system",
                channel_id="system",
            )
        except Exception:
            logger.debug(
                "thread wake enqueue skipped thread=%s", thread_id, exc_info=True
            )
            return False
        loop = asyncio.get_running_loop()
        self._loop = loop
        future: asyncio.Future[int] = loop.create_future()
        # Prevent "Future exception was never retrieved" on fire-and-forget wakes.
        future.add_done_callback(_consume_future_exception)
        self._wake_scheduled.add(thread_id)
        queue = self._queue(thread_id)
        queue.put_nowait((store, record, runner, future, True))
        self._ensure_worker(thread_id, queue)
        return True

    @staticmethod
    def _has_wakeable_inbox(store: ThreadStore, thread_id: str) -> bool:
        try:
            state = store.load_state(thread_id)
        except Exception:
            return False
        return any(bool(getattr(item, "wake", False)) for item in state.pending_inbox)

    def _commit_with_retry(
        self,
        store: ThreadStore,
        thread_id: str,
        turn_id: int,
        base_seq: int,
        payload: CommitPayload,
        *,
        turn_status: TurnStatus = "committed",
        error: str | None = None,
    ) -> int:
        try:
            return store.commit_turn(
                thread_id,
                turn_id,
                base_seq=base_seq,
                events=payload.events,
                checkpoint=payload.checkpoint,
                consumed_inbox_ids=payload.consumed_inbox_ids,
                turn_status=turn_status,
                error=error,
            )
        except ThreadConflict as exc:
            if "head 已变化" not in str(exc):
                raise
            logger.warning(
                "thread commit conflict thread=%s turn=%s, merging competing events before retry",
                thread_id,
                turn_id,
            )
            refreshed = store.refresh_running_base_seq(thread_id, turn_id)
            merged_checkpoint = payload.checkpoint
            try:
                from dataclasses import replace

                from agent_core.thread.context_builder import ContextBuilder

                competing = store.events_after(thread_id, base_seq)
                if competing:
                    builder = ContextBuilder()
                    extra_msgs = [
                        m
                        for ev in competing
                        for m in [builder._render_event(ev)]
                        if m is not None
                    ]
                    if extra_msgs:
                        # Preserve competing committed messages alongside this turn's checkpoint.
                        base_msgs = list(payload.checkpoint.recent_messages or [])
                        merged_checkpoint = replace(
                            payload.checkpoint,
                            recent_messages=base_msgs + extra_msgs,
                        )
            except Exception:
                logger.debug("merge competing checkpoint events skipped", exc_info=True)
            return store.commit_turn(
                thread_id,
                turn_id,
                base_seq=refreshed,
                events=payload.events,
                checkpoint=merged_checkpoint,
                consumed_inbox_ids=payload.consumed_inbox_ids,
                turn_status=turn_status,
                error=error,
            )

    def _fail_turn(
        self, store: ThreadStore, thread_id: str, turn_id: int, error: str
    ) -> None:
        try:
            store.mark_turn(thread_id, turn_id, "failed", error=error)
        except Exception:
            logger.debug(
                "mark_turn failed thread=%s turn=%s", thread_id, turn_id, exc_info=True
            )
        try:
            store.append_inbox(
                thread_id,
                "system",
                {
                    "text": f"上一轮执行失败: {error}",
                    "turn_id": turn_id,
                    "status": "failed",
                },
                wake=False,
                dedupe_key=f"turn_failed:{thread_id}:{turn_id}",
            )
        except Exception:
            logger.debug("failure inbox skipped thread=%s", thread_id, exc_info=True)

    def _queue(self, thread_id: str) -> asyncio.Queue:
        queue = self._queues.get(thread_id)
        if queue is None:
            queue = asyncio.Queue()
            self._queues[thread_id] = queue
        return queue

    def _ensure_worker(self, thread_id: str, queue: asyncio.Queue) -> None:
        worker = self._workers.get(thread_id)
        if worker is not None and not worker.done():
            return
        self._workers[thread_id] = asyncio.create_task(
            self._worker(thread_id, queue), name=f"thread-{thread_id}"
        )

    @staticmethod
    def _max_wakeable_inbox_id(store: ThreadStore, thread_id: str) -> int:
        try:
            state = store.load_state(thread_id)
        except Exception:
            return 0
        ids = [
            int(getattr(item, "inbox_id", 0) or 0)
            for item in state.pending_inbox
            if bool(getattr(item, "wake", False))
        ]
        return max(ids) if ids else 0

    async def shutdown(self) -> None:
        """Cancel and await all active per-thread worker tasks cleanly."""
        workers = list(self._workers.values())
        for task in workers:
            if not task.done():
                task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._workers.clear()
        self._queues.clear()

    async def _worker(self, thread_id: str, queue: asyncio.Queue) -> None:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=self._idle_seconds)
            except asyncio.TimeoutError:
                if queue.empty():
                    self._workers.pop(thread_id, None)
                    self._queues.pop(thread_id, None)
                    return
                continue
            store, record, runner, future, is_wake = item
            turn_key = (thread_id, record.turn_id)
            if turn_key in self._cancelled_turns:
                self._cancelled_turns.discard(turn_key)
                self._timed_out_turns.discard(turn_key)
                if is_wake:
                    self._wake_scheduled.discard(thread_id)
                if not future.done():
                    future.set_exception(asyncio.TimeoutError("turn timeout"))
                queue.task_done()
                continue

            self._running[thread_id] = record
            done_event = asyncio.Event()
            self._running_done_events[thread_id] = done_event
            turn_failed = False
            turn_committed = False
            started_max_inbox_id = (
                self._max_wakeable_inbox_id(store, thread_id) if is_wake else 0
            )
            try:
                # Before executing a cron or cross-Thread turn, opportunistically flush any
                # unsynced sibling Threads of this owner into LIVE_STATE (fast no-op when synced).
                try:
                    from system.automation.live_state_worker import (
                        get_live_state_worker,
                    )

                    live_worker = get_live_state_worker()
                    if live_worker is not None:
                        tmeta = store.get_thread(thread_id)
                        if tmeta is None or tmeta.kind in ("chat", "cron"):
                            is_cron_turn = bool(
                                (tmeta is not None and tmeta.kind == "cron")
                                or record.kind == "cron"
                            )
                            await live_worker.flush_owner_before_turn(
                                store,
                                current_thread_id=thread_id,
                                is_cron=is_cron_turn,
                                channel_id=record.channel_id or "",
                            )
                except Exception as exc:
                    logger.warning(
                        "thread pre-turn live_state flush failed thread=%s: %s",
                        thread_id,
                        exc,
                        exc_info=True,
                    )

                base_seq = store.start_turn(thread_id, record.turn_id)
                runner_task = asyncio.create_task(
                    runner(record, base_seq),
                    name=f"thread-turn-{thread_id}-{record.turn_id}",
                )
                self._running_tasks[thread_id] = (record.turn_id, runner_task)
                payload = await runner_task
                timed_out = turn_key in self._timed_out_turns
                if payload.status == "interrupted" or timed_out:
                    eff_reason = (
                        "turn timeout"
                        if timed_out
                        else (payload.error or "turn cancelled")
                    )
                    if payload.events:
                        head = self._commit_with_retry(
                            store,
                            thread_id,
                            record.turn_id,
                            base_seq,
                            payload,
                            turn_status="interrupted",
                            error=eff_reason,
                        )
                        turn_committed = True
                        logger.info(
                            "thread turn partial-committed (interrupted) "
                            "thread=%s turn=%s head_seq=%s events=%d reason=%s",
                            thread_id,
                            record.turn_id,
                            head,
                            len(payload.events),
                            eff_reason,
                        )
                    else:
                        turn_failed = True
                        store.mark_turn(
                            thread_id,
                            record.turn_id,
                            "interrupted",
                            error=eff_reason,
                        )
                    if not future.done():
                        if timed_out:
                            future.set_exception(asyncio.TimeoutError(eff_reason))
                        elif payload.original_error is not None:
                            future.set_exception(payload.original_error)
                        else:
                            future.cancel()
                else:
                    head = self._commit_with_retry(
                        store, thread_id, record.turn_id, base_seq, payload
                    )
                    turn_committed = True
                    if not future.done():
                        future.set_result(head)
            except asyncio.CancelledError:
                turn_failed = True
                timed_out = turn_key in self._timed_out_turns
                reason = "turn timeout" if timed_out else "turn cancelled"
                logger.warning(
                    "thread turn %s thread=%s turn=%s",
                    reason,
                    thread_id,
                    record.turn_id,
                )
                try:
                    store.mark_turn(
                        thread_id, record.turn_id, "interrupted", error=reason
                    )
                except Exception:
                    logger.debug(
                        "mark_turn interrupted failed thread=%s turn=%s",
                        thread_id,
                        record.turn_id,
                        exc_info=True,
                    )
                if not future.done():
                    if timed_out:
                        future.set_exception(asyncio.TimeoutError(reason))
                    else:
                        future.cancel()
                # If the worker task itself is being cancelled (daemon shutdown),
                # propagate CancelledError; if only the inner runner_task was
                # cancelled (e.g. turn timeout), keep the worker loop healthy.
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
            except Exception as exc:
                turn_failed = True
                logger.warning(
                    "thread commit failed thread=%s turn=%s: %s",
                    thread_id,
                    record.turn_id,
                    exc,
                )
                self._fail_turn(store, thread_id, record.turn_id, str(exc))
                if not future.done():
                    future.set_exception(exc)
            finally:
                self._running_tasks.pop(thread_id, None)
                self._running.pop(thread_id, None)
                self._ask_user_route.pop(thread_id, None)
                self._cancelled_turns.discard(turn_key)
                self._timed_out_turns.discard(turn_key)
                if self._running_done_events.get(thread_id) is done_event:
                    self._running_done_events.pop(thread_id, None)
                done_event.set()
                if is_wake:
                    self._wake_scheduled.discard(thread_id)
                queue.task_done()
                current_task = asyncio.current_task()
                worker_cancelling = (
                    current_task is not None and current_task.cancelling() > 0
                )
                if turn_committed and not worker_cancelling:
                    # Strictly AFTER commit_turn(): flush deferred cron child archive
                    # only if no more wakeable inbox items remain pending.
                    try:
                        from system.automation.cron_thread_notify import (
                            flush_deferred_cron_archive,
                        )

                        flush_deferred_cron_archive(
                            f"thread:{store.owner_ref}:{thread_id}",
                            ignore_pending_wake=False,
                        )
                    except Exception:
                        logger.debug(
                            "thread post-commit deferred cron archive skipped thread=%s",
                            thread_id,
                            exc_info=True,
                        )
                    # Schedule debounced Sleep-time LIVE_STATE update for this Thread
                    try:
                        from system.automation.live_state_worker import (
                            get_live_state_worker,
                        )

                        live_worker = get_live_state_worker()
                        if live_worker is not None:
                            live_worker.notify_turn_committed(
                                store,
                                thread_id,
                                channel_id=record.channel_id or "",
                            )
                    except Exception as exc:
                        logger.warning(
                            "thread post-commit live_state notify failed thread=%s: %s",
                            thread_id,
                            exc,
                            exc_info=True,
                        )
                    # Schedule non-blocking small-model auto-naming for unlocked placeholder Threads
                    try:
                        from system.automation.thread_titler import (
                            get_thread_titler,
                        )

                        titler = get_thread_titler()
                        if titler is not None:
                            titler.notify_turn_committed(store, thread_id)
                    except Exception as exc:
                        logger.warning(
                            "thread post-commit auto-title notify failed thread=%s: %s",
                            thread_id,
                            exc,
                            exc_info=True,
                        )
                    # Schedule silent 2h-idle topic digest (or flush deferred digest cards on main Thread)
                    try:
                        from system.automation.topic_digest_worker import (
                            get_topic_digest_worker,
                        )

                        digest_worker = get_topic_digest_worker()
                        if digest_worker is not None:
                            digest_worker.notify_turn_committed(store, thread_id)
                    except Exception as exc:
                        logger.warning(
                            "thread post-commit topic_digest notify failed thread=%s: %s",
                            thread_id,
                            exc,
                            exc_info=True,
                        )
                # Strictly AFTER commit_turn() or failure cleanup: if no other
                # turn is queued and wakeable inbox items exist, schedule the
                # next wake turn inside this single-writer worker. Never spin
                # infinitely if a wake turn itself failed unless NEW inbox items arrived.
                should_wake = (
                    not worker_cancelling
                    and queue.empty()
                    and self._wake_runner_factory is not None
                )
                if should_wake and is_wake and turn_failed:
                    should_wake = (
                        self._max_wakeable_inbox_id(store, thread_id)
                        > started_max_inbox_id
                    )
                if should_wake:
                    try:
                        self._enqueue_wake_on_loop(store, thread_id)
                    except Exception:
                        logger.debug(
                            "thread post-commit inbox wake skipped thread=%s",
                            thread_id,
                            exc_info=True,
                        )


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    if fut.cancelled():
        return
    try:
        fut.exception()
    except Exception:
        pass
