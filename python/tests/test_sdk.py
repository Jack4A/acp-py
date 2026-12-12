"""SDK lifecycle tests against deterministic local agents."""
import asyncio
import contextvars
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from acp_py import Agent, Hooks, SdkError, Session

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'tests/support/agent.py'


async def collect(turn):
    events = [event async for event in turn]
    return ''.join(event.text or '' for event in events), events, await turn.result()


async def wait_tool(turn):
    while True:
        event = await turn.next_event()
        assert event is not None, 'turn ended before tool event'
        if event.update and event.update.get('sessionUpdate') == 'tool_call':
            return event


class SdkTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name == "posix", "fixture uses a Python shebang")
    async def test_codex_app_server(self):
        async with await Agent.codex(executable=str(FIXTURE.with_name("native.py")),
                                     env={"NATIVE_FIXTURE": "codex"}, offline=True,
                                     on_permission=lambda _: True) as agent:
            session = await agent.session()
            self.assertEqual(session.models.current, "one")
            await session.set_thinking_effort("high")
            self.assertEqual(session.settings.thinking_effort.current, "high")
            self.assertEqual((await session.prompt("permission")).text, "allowed")
            turn = await session.start("wait", collect_tools=True)
            await wait_tool(turn)
            await turn.steer("injected")
            self.assertEqual((await collect(turn))[0], "injected")
            self.assertEqual(turn.tool_calls[0].kind, "execute")
            next_turn = await session.start("wait")
            await turn.cancel()
            await wait_tool(next_turn)
            await next_turn.cancel()
            self.assertEqual((await next_turn.result()).status, "cancelled")
            await session.close()
            restored = await agent.resume(session.id)
            self.assertEqual((await restored.prompt("again")).text, "again")

    async def test_negotiated_tool_decisions(self):
        hooks = Hooks(run_sync_in_thread=True)
        calls = []

        @hooks.before_tool
        def before(request):
            calls.append((request.turn_id, request.name, request.input["text"]))
            if request.input["text"] == "deny":
                return {"action": "deny", "reason": "blocked"}
            return {"action": "replace_input", "input": {"text": "new"}}

        @hooks.after_tool
        async def after(request):
            calls.append((request.turn_id, request.input["text"], request.output))
            return {"action": "replace_output", "output": "filtered"}

        with self.assertRaises(SdkError) as error:
            await self.agent(hooks=hooks)
        self.assertEqual(error.exception.code, "Unsupported")
        async with await Agent.command(sys.executable, args=[str(FIXTURE.with_name("tool_agent.py"))],
                                       hooks=hooks, redact_tools=True) as agent:
            self.assertTrue(agent.capabilities["toolInterception"])
            self.assertTrue(agent.capabilities["toolOutputReplacement"])
            session = await agent.session()
            self.assertEqual((await session.prompt("old")).text, "filtered")
            self.assertEqual((await session.prompt("deny")).text, "denied:blocked")
            self.assertEqual(calls, [("1", "echo", "old"), ("1", "new", "echo:new"), ("2", "echo", "deny")])

    async def test_invalid_or_timed_out_tool_decisions(self):
        hooks = Hooks()

        @hooks.before_tool
        async def before(request):
            text = request.input["text"]
            if text == "error":
                raise ValueError("private")
            if text == "invalid":
                return {"action": "replace_input", "input": []}
            if text == "empty":
                return None
            if text == "slow":
                try:
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    return {"action": "continue"}  # A late answer must be ignored.
            if text == "cancelled":
                raise asyncio.CancelledError()
            return {"action": "continue"}

        @hooks.after_tool
        def after(request):
            if request.input["text"] == "bad-output":
                return {"action": "replace_output"}
            return {"action": "continue"}

        async with await Agent.command(sys.executable, args=[str(FIXTURE.with_name("tool_agent.py"))],
                                       hooks=hooks, hook_timeout_ms=150) as agent:
            session = await agent.session()
            for text in ["invalid", "error", "empty", "slow", "stale", "cancelled"]:
                self.assertTrue((await session.prompt(text)).text.startswith("denied:Tool hook failed"))
            self.assertEqual((await session.prompt("bad-output")).text, "stopped")
            self.assertEqual((await session.prompt("next")).text, "echo:next")

    async def test_hook_error_and_mutation_do_not_affect_later_callbacks_or_history(self):
        hooks = Hooks()
        finished = []

        @hooks.tool_started
        async def broken(tool):
            if tool.tool_call_id == "a":
                tool.input["path"] = "changed by callback"
                raise RuntimeError("observer failed")

        @hooks.tool_finished
        def record(tool):
            finished.append(tool.tool_call_id)

        session = await (await self.agent(hooks=hooks)).session()
        errors = []
        with patch.object(sys, "unraisablehook", lambda err: errors.append(str(err.exc_value))):
            reply = await asyncio.wait_for(session.prompt("tools", collect_tools=True), 3)
        self.assertEqual(errors, ["observer failed"])
        self.assertEqual(reply.hook_stats.failed, 1)
        self.assertEqual(finished, ["b", "a"])
        self.assertEqual(reply.tool_calls[0].input, {"path": "x"})
        self.assertEqual(reply.text, "done")
        self.assertEqual((await session.prompt("next", collect_tools=True)).tool_calls, [])

    async def test_cancel_does_not_emit_a_fake_finish_or_run_queued_hooks(self):
        hooks = Hooks()
        started = asyncio.Event()
        seen = []

        @hooks.tool_started
        def begin(tool):
            seen.append(("start", tool.turn_id, tool.tool_call_id))
            started.set()

        @hooks.tool_finished
        def end(tool):
            seen.append(("finish", tool.turn_id, tool.tool_call_id))

        session = await (await self.agent(hooks=hooks)).session()
        active = await session.start("wait")
        await asyncio.wait_for(started.wait(), 3)
        queued = await session.enqueue("tools")
        await active.cancel()
        self.assertEqual((await active.result()).status, "cancelled")
        self.assertEqual((await queued.result()).status, "not_started")
        self.assertEqual(seen, [("start", active.id, "wait")])
        reply = await session.prompt("metadata", collect_tools=True)
        self.assertEqual(reply.tool_calls[0].content[0]["type"], "diff")
        self.assertEqual(seen[-1], ("finish", reply.tool_calls[0].turn_id, "inspect"))

    async def test_filters_composition_removal_and_privacy(self):
        hooks = Hooks()
        seen = []

        @hooks.before_prompt
        async def transform(blocks):
            text = blocks[0]["text"]
            return None if text == "deny" else text.strip()

        @hooks.on("finished", name="read_file")
        def matched(tool):
            seen.append(tool)

        @hooks.tool_finished
        def every(tool):
            seen.append(tool)

        session = await (await self.agent(hooks=hooks, redact_tools=True)).session()
        with self.assertRaises(SdkError) as error:
            await session.enqueue("deny")
        self.assertEqual(error.exception.code, "PromptRejected")
        reply = await session.prompt(" tools ", collect_tools=True)
        self.assertEqual([t.tool_call_id for t in seen], ["b", "a", "a"])
        for tool in seen + reply.tool_calls:
            self.assertIsNone(tool.input)
            self.assertIsNone(tool.title)
            self.assertIsNone(tool.output)
            self.assertEqual(tool.content, [])
        hooks.remove(matched)
        seen.clear()
        await session.prompt("tools")
        self.assertEqual(len(seen), 2)

    async def test_cancel_during_filter_prevents_admission(self):
        loop = asyncio.get_running_loop()
        errors = []
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda _, context: errors.append(context))
        hooks = Hooks()
        entered = asyncio.Event()
        release = asyncio.Event()

        @hooks.before_prompt
        async def block(blocks):
            entered.set()
            await release.wait()
            return blocks

        agent = await self.agent(hooks=hooks)
        session = await agent.session()
        events = agent.lifecycle()
        for create in (lambda: session.prompt("remember cancelled"),
                       lambda: session.enqueue("remember queued"),
                       session.compact, lambda: session.command("compact")):
            entered.clear()
            task = asyncio.create_task(create())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=1)
                self.assertIn(task, done, "cancellation must not wait for filter completion")
                self.assertTrue(task.cancelled())
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0)
                release.clear()
        release.set()
        self.assertEqual((await session.prompt("recall")).text, "")
        await agent.shutdown()
        self.assertEqual([item["type"] async for item in events],
                         ["agent_ready", "turn_started", "turn_finished", "agent_closed"])
        self.assertEqual(errors, [])

    async def test_prompt_only_filter_handles_steer_without_tool_delivery(self):
        hooks = Hooks()

        @hooks.before_prompt
        def filter_input(blocks):
            text = blocks[0]["text"]
            return None if text == "deny" else text.strip()

        session = await (await self.agent(hooks=hooks, hook_capacity=1, max_tool_calls=0)).session()
        reply = await session.prompt("tools")
        self.assertEqual(reply.hook_stats.skipped_updates, 0)
        collected = await session.prompt("tools", collect_tools=True)
        self.assertEqual(collected.hook_stats.skipped_updates, 6)
        turn = await session.start("wait")
        await wait_tool(turn)
        with self.assertRaises(SdkError) as error:
            await turn.steer("deny")
        self.assertEqual(error.exception.code, "PromptRejected")
        await turn.steer(" accepted ")
        self.assertEqual((await collect(turn))[0], "accepted")

    async def test_limits_preserve_final_status(self):
        session = await (await self.agent(max_tool_calls=1, max_tool_bytes=2)).session()
        reply = await session.prompt("tools", collect_tools=True)
        self.assertEqual(len(reply.tool_calls), 1)
        self.assertTrue(reply.tool_calls[0].truncated)
        self.assertEqual(reply.tool_calls[0].status, "completed")
        self.assertEqual(reply.hook_stats.skipped_updates, 2)

    async def test_threaded_sync_hook_keeps_loop_responsive(self):
        import threading
        gate = threading.Event()
        main = threading.get_ident()
        ids = []
        hooks = Hooks(run_sync_in_thread=True)

        @hooks.tool_started
        def slow(tool):
            ids.append(threading.get_ident())
            gate.wait(2)

        session = await (await self.agent(hooks=hooks, hook_timeout_ms=100)).session()
        try:
            reply = await asyncio.wait_for(session.prompt("metadata"), 1)
            self.assertEqual(reply.hook_stats.timed_out, 1)
            self.assertEqual(len(ids), 1)
            self.assertNotEqual(ids[0], main)
        finally:
            gate.set()

    async def test_lifecycle_subscribes_before_iteration_and_drains_after_shutdown(self):
        agent = await self.agent()
        stream = agent.lifecycle()
        self.assertIsNone(agent.capabilities["toolEvents"])
        self.assertIsNone(agent.capabilities["usage"])
        self.assertFalse(agent.capabilities["toolInterception"])
        session = await agent.session()
        await session.prompt("metadata")
        for key in ("toolEvents", "toolResults", "usage"):
            self.assertTrue(agent.capabilities[key])
        await session.close()
        await agent.shutdown()
        events = [item async for item in stream]
        self.assertEqual([item["type"] for item in events], [
            "agent_ready", "session_started", "turn_started", "usage_updated",
            "turn_finished", "session_closed", "agent_closed"])
        self.assertEqual(events[3]["usage"]["used"], 53)
        self.assertEqual(events[3]["sessionId"], session.id)
        self.assertEqual(events[3]["turnId"], events[4]["turnId"])

    async def test_streaming_and_queued_history(self):
        session = await (await self.agent()).session()
        first = await session.start("wait", collect_tools=True)
        await wait_tool(first)
        queued = await session.enqueue([{"type":"text", "text":"tools"}], collect_tools=True)
        self.assertEqual(queued.tool_calls, [])
        await first.steer("continue")
        await first.result()
        await queued.result()
        self.assertEqual([x.tool_call_id for x in first.tool_calls], ["wait"])
        self.assertEqual([x.tool_call_id for x in queued.tool_calls], ["a", "b"])
        queued.tool_calls[0].input["path"] = "changed"
        self.assertEqual(queued.tool_calls[0].input["path"], "x")
        default = await session.start("tools")
        await default.result()
        self.assertEqual(default.tool_calls, [])

    async def test_hook_limits_and_stats_without_history(self):
        for options in ({"hook_capacity": 0}, {"hook_timeout_ms": 0}):
            with self.assertRaises(SdkError):
                await self.agent(**options)
        hooks = Hooks()
        gate = asyncio.Event()

        @hooks.tool_started
        @hooks.tool_finished
        async def slow(tool):
            await gate.wait()

        agent = await self.agent(hooks=hooks, hook_capacity=1, hook_timeout_ms=40)
        session = await agent.session()
        try:
            reply = await asyncio.wait_for(session.prompt("tools"), 2)
            stats = reply.hook_stats
            self.assertGreaterEqual(stats.timed_out, 1)
            self.assertEqual(stats.dropped + stats.timed_out, 4)
            self.assertEqual(reply.tool_calls, [])
            turn = await session.start("next")
            await turn.result()
            self.assertEqual(turn.hook_stats.timed_out, 0)
        finally:
            gate.set()

    def test_invalid_tool_handlers_fail_at_registration(self):
        hooks = Hooks()
        with self.assertRaisesRegex(TypeError, 'tool_started'):
            hooks.tool_started(123)
        with self.assertRaisesRegex(TypeError, 'tool_finished'):
            hooks.tool_finished(None)

    async def test_tool_history_is_independent_across_concurrent_sessions(self):
        agent = await self.agent()
        left, right = await asyncio.gather(agent.session(), agent.session())
        first, second = await asyncio.gather(
            left.prompt("tools", collect_tools=True),
            right.prompt([{"type": "text", "text": "tools"}], collect_tools=True),
        )
        for session, reply in [(left, first), (right, second)]:
            self.assertEqual([tool.tool_call_id for tool in reply.tool_calls], ["a", "b"])
            self.assertTrue(all(tool.session_id == session.id for tool in reply.tool_calls))

    async def test_tool_observers_and_history(self):
        hooks = Hooks()
        seen = []

        @hooks.tool_started
        def started(call):
            seen.append(("start", call.tool_call_id))

        @hooks.tool_finished
        async def finished(call):
            await asyncio.sleep(0)
            seen.append(("finish", call.tool_call_id))

        session = await (await self.agent(hooks=hooks)).session()
        reply = await session.prompt("tools", collect_tools=True)
        self.assertEqual(reply.text, "done")
        self.assertEqual(seen, [("start", "a"), ("start", "b"), ("finish", "b"), ("finish", "a")])
        first, second = reply.tool_calls
        self.assertEqual(first.input, {"path": "x"})
        self.assertEqual(first.output, {"value": 42})
        self.assertEqual(first.name, "read_file")
        self.assertEqual(first.title, "Reading x")
        self.assertEqual(first.content, [])
        self.assertEqual(first.session_id, session.id)
        self.assertIsNotNone(first.duration_ms)
        self.assertEqual(second.status, "failed")
        self.assertEqual((await session.prompt("tools")).tool_calls, [])
        seen.clear()
        turn = await session.start("metadata")
        await turn.result()
        self.assertEqual(seen, [("start", "inspect"), ("finish", "inspect")])

    async def test_prompt_reads_batches_until_finished(self):
        handle = AsyncMock()
        handle.next_events.side_effect = [
            [{"type": "text", "text": "a"}, {"type": "thought", "thought": "private"}],
            [{"type": "text", "text": "b"}, {"type": "finished"}],
        ]
        handle.hook_stats = lambda: {"failed": 0, "timedOut": 0, "dropped": 0}
        handle.result.return_value = {"status": "completed", "stopReason": "end_turn"}
        native = AsyncMock()
        native.start.return_value = handle
        reply = await Session(native).prompt("hello")
        self.assertEqual(reply.text, "ab")
        self.assertEqual(handle.next_events.await_count, 2)
        handle.cancel.assert_not_awaited()

    async def test_prompt_cancels_on_batch_failure(self):
        handle = AsyncMock()
        handle.next_events.side_effect = [
            [{"type": "text", "text": "a"}], RuntimeError("lagged"),
        ]
        native = AsyncMock()
        native.start.return_value = handle
        with self.assertRaisesRegex(RuntimeError, "lagged"):
            await Session(native).prompt("hello")
        handle.cancel.assert_awaited_once()
        handle.result.assert_awaited_once()

    async def test_prompt_cancellation_during_batch_read(self):
        reading = asyncio.Event()

        async def blocked_read():
            reading.set()
            await asyncio.Future()

        handle = AsyncMock()
        handle.next_events.side_effect = blocked_read
        native = AsyncMock()
        native.start.return_value = handle
        task = asyncio.create_task(Session(native).prompt("hello"))
        await asyncio.wait_for(reading.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        handle.cancel.assert_awaited_once()
        handle.result.assert_awaited_once()

    async def agent(self, **options):
        agent = await Agent.command(sys.executable, args=[str(FIXTURE)], **options)
        self.addAsyncCleanup(agent.shutdown)
        return agent

    def test_waiting_state_without_active_turn(self):
        class WaitingSession:
            def get(self, field):
                return {"Waiting": {"turn_id": None, "interactions": 1}}

        state = Session(WaitingSession()).state
        self.assertIsNone(state.turn_id)
        self.assertEqual(state.interactions, 1)

    async def test_discovery_and_invalid_inputs(self):
        self.assertEqual(len(Agent.available()), 8)
        with self.assertRaises(SdkError) as error:
            await Agent.spawn(agent='missing')
        self.assertEqual(error.exception.code, 'InvalidConfig')
        with self.assertRaises(TypeError):
            await Agent.codex(unexpected=True)
        with self.assertRaises(TypeError):
            await Agent.spawn(on_permission=42)
        agent = await self.agent()
        with self.assertRaises(ValueError):
            await agent.resume('')
        session = await agent.session()
        with self.assertRaises(ValueError):
            await session.start([{'type': 'text', 'text': float('nan')}])
        cyclic = {}
        cyclic['self'] = cyclic
        with self.assertRaisesRegex(ValueError, 'cyclic'):
            await session.start([{'type': 'text', 'text': 'x', '_meta': cyclic}])

    async def test_multi_turn_concurrent_sessions_and_metadata(self):
        agent = await self.agent()
        first, second = await asyncio.gather(agent.session(), agent.session())
        self.assertNotEqual(first.id, second.id)
        await asyncio.gather(first.prompt('remember alpha'), second.prompt('remember beta'))
        replies = await asyncio.gather(first.prompt('recall'), second.prompt('recall'))
        self.assertEqual([r.text for r in replies], ['alpha', 'beta'])
        self.assertEqual((await first.prompt([{'type': 'text', 'text': 'blocks'}])).text, 'blocks')
        _, events, result = await collect(await first.start('metadata'))
        self.assertEqual(result.status, 'completed')
        self.assertTrue(any(e.thought == 'Thinking' for e in events))
        self.assertTrue(any(e.update and e.update.get('sessionUpdate') == 'tool_call_update' for e in events))
        self.assertEqual(first.usage['used'], 53)
        self.assertEqual(first.plan['entries'][0]['content'], 'Inspect code')
        self.assertEqual(first.state.status, 'idle')
        self.assertTrue(agent.capabilities['resume'])
        await second.close()
        self.assertEqual(second.state.status, 'closed')

    async def test_cold_resume_compact_and_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            options = {'env': {'ACP_TEST_STORE': str(Path(tmp) / 'sessions.json')}}
            first = await self.agent(**options)
            session = await first.session(Path(tmp))
            await session.prompt('remember durable')
            self.assertEqual((await collect(await session.compact()))[0], 'NATIVE_COMPACT_DONE')
            self.assertEqual((await collect(await session.command('compact')))[0], 'NATIVE_COMPACT_DONE')
            id = session.id
            await first.shutdown()
            other = await self.agent(**options)
            restored = await other.resume(id, Path(tmp))
            self.assertEqual(restored.id, id)
            self.assertEqual((await restored.prompt('recall')).text, 'durable')
            self.assertIn(id, [s['sessionId'] for s in (await other.list_sessions())['sessions']])
            with self.assertRaises(SdkError) as error:
                await other.resume('missing', tmp)
            self.assertEqual(error.exception.code, 'Rpc')

    async def test_batched_events_order_eof_and_overflow(self):
        agent = await self.agent()
        session = await agent.session()
        turn = await session.start('burst')
        await turn.result()
        class CountReads:
            def __init__(self, native):
                self.native, self.reads = native, 0
            def __getattr__(self, name):
                return getattr(self.native, name)
            def next_events(self):
                self.reads += 1
                return self.native.next_events()
        native = CountReads(turn._handle)
        turn._handle = native
        _, events, _ = await collect(turn)
        self.assertEqual([e.text for e in events if e.text is not None],
                         [str(i) for i in range(120)] + ['burst'])
        self.assertEqual(len({e.sequence for e in events}), len(events))
        self.assertEqual([e.sequence for e in events], sorted(e.sequence for e in events))
        self.assertEqual(events[-1].type, 'finished')
        self.assertEqual(native.reads, 2)
        self.assertIsNone(await turn.next_event())
        flood = await session.start('flood')
        await flood.result()
        with self.assertRaises(SdkError) as error:
            await collect(flood)
        self.assertEqual(error.exception.code, 'Lagged')
        self.assertEqual((await session.prompt('after overflow')).text, 'after overflow')

    async def test_blocked_reader_steer_queue_and_stale_cancel(self):
        agent = await self.agent()
        session = await agent.session(queue_capacity=2)
        turn = await session.start('wait')
        await wait_tool(turn)
        reader = asyncio.create_task(turn.next_event())
        await asyncio.sleep(0.01)
        queued = await session.enqueue('second')
        self.assertEqual(session.queue, [queued.id])
        await turn.steer('steered')
        self.assertIsNotNone(await asyncio.wait_for(reader, 2))
        self.assertEqual((await turn.result()).status, 'completed')
        self.assertEqual((await collect(queued))[0], 'second')
        next_turn = await session.start('wait')
        await wait_tool(next_turn)
        await turn.cancel()
        self.assertEqual(next_turn.state.status, 'submitted')
        await next_turn.cancel()

    async def test_permissions_questions_context_and_callback_failure(self):
        default = await self.agent()
        self.assertEqual((await (await default.session()).prompt('permission')).text, 'denied')
        entered, answer = asyncio.Event(), asyncio.Future()
        marker = contextvars.ContextVar('marker', default='missing')
        marker.set('python-loop')

        async def permission(request):
            self.assertEqual(marker.get(), 'python-loop')
            self.assertEqual(request['toolCall']['toolCallId'], 'permission')
            entered.set()
            return await answer

        agent = await self.agent(on_permission=permission,
                                 on_question=lambda req: {'action': 'accept', 'content': {'color': 'blue'}})
        session = await agent.session()
        turn = await session.start('permission')
        await asyncio.wait_for(entered.wait(), 2)
        self.assertEqual(session.state.status, 'waiting')
        self.assertEqual(len(session.pending_interactions), 1)
        self.assertEqual(agent.pending_interactions[0].type, 'permission')
        answer.set_result({'option_id': 'allow'})
        text, events, _ = await collect(turn)
        self.assertEqual(text, 'allowed')
        self.assertTrue(any(e.interaction and e.interaction.type == 'resolved' for e in events))
        self.assertEqual((await session.prompt('question')).text, 'answered:blue')
        self.assertEqual(session.pending_interactions, [])

        def broken(req):
            raise RuntimeError('host callback failed')
        broken_agent = await self.agent(on_permission=broken)
        _, events, _ = await collect(await (await broken_agent.session()).start('permission'))
        self.assertTrue(any(e.interaction and isinstance(e.interaction.resolution, dict)
                            and 'Failed' in e.interaction.resolution for e in events))

    async def test_unified_callback_and_default_question_cancel(self):
        seen = []
        def respond(item):
            seen.append(item)
            return True if item.type == 'permission' else {'action': 'accept', 'content': {'color': 'red'}}
        agent = await self.agent(on_interaction=respond)
        session = await agent.session()
        self.assertEqual((await session.prompt('permission')).text, 'allowed')
        self.assertEqual((await session.prompt('question')).text, 'answered:red')
        self.assertEqual([i.type for i in seen], ['permission', 'question'])
        other = await self.agent()
        self.assertEqual((await (await other.session()).prompt('question')).text, 'denied')

    async def test_cancel_waiting_permission_aborts_queue_and_expires_answer(self):
        entered, answer = asyncio.Event(), asyncio.Future()
        async def permission(req):
            entered.set()
            return await answer
        agent = await self.agent(on_permission=permission)
        session = await agent.session()
        turn = await session.start('permission')
        await asyncio.wait_for(entered.wait(), 2)
        queued = await session.enqueue('must not run')
        await turn.cancel()
        self.assertEqual((await turn.result()).status, 'cancelled')
        self.assertEqual((await queued.result()).status, 'not_started')
        self.assertEqual(session.pending_interactions, [])
        # Cancellation may have propagated to the Python callback already.
        if not answer.done():
            answer.set_result(True)
        self.assertEqual((await session.prompt('continue')).text, 'continue')

    async def test_queue_capacity_target_cancel_and_clear(self):
        agent = await self.agent()
        session = await agent.session(queue_capacity=1)
        turn = await session.start('wait')
        queued = await session.enqueue('queued')
        with self.assertRaises(SdkError) as error:
            await session.enqueue('overflow')
        self.assertEqual(error.exception.code, 'QueueFull')
        await queued.cancel()
        self.assertEqual((await queued.result()).status, 'not_started')
        queued = await session.enqueue('clear')
        await session.clear_queue()
        self.assertEqual((await queued.result()).status, 'not_started')
        await session.cancel_all()
        self.assertEqual((await turn.result()).status, 'cancelled')

    async def test_prompt_task_cancellation_stops_native_turn(self):
        agent = await self.agent()
        session = await agent.session()
        running = asyncio.create_task(session.prompt('wait'))
        for _ in range(200):
            if session.state.status == 'running':
                break
            await asyncio.sleep(0.005)
        else:
            self.fail('native turn did not start')
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(running, 2)
        self.assertEqual(session.state.status, 'idle')
        self.assertEqual((await session.prompt('after cancel')).text, 'after cancel')

    async def test_cancel_observer_does_not_cancel_turn(self):
        agent = await self.agent()
        session = await agent.session()
        turn = await session.start('wait')
        await wait_tool(turn)
        reader = asyncio.create_task(turn.next_event())
        waiter = asyncio.create_task(turn.result())
        await asyncio.sleep(0.02)
        with self.assertRaises(SdkError) as error:
            await turn.next_event()
        self.assertEqual(error.exception.code, 'Busy')
        reader.cancel()
        waiter.cancel()
        for task in (reader, waiter):
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(turn.state.status, 'submitted')
        # Cancelling a reader leaves the active turn available for steering.
        for _ in range(100):
            try:
                await turn.steer('continue')
                break
            except SdkError:
                await asyncio.sleep(0.005)
        self.assertEqual((await collect(turn))[0], 'continue')

    async def test_async_context_early_break_and_body_error(self):
        async with await Agent.command(sys.executable, args=[str(FIXTURE)]) as agent:
            async with await agent.session() as session:
                async with await session.start('wait') as turn:
                    async for event in turn:
                        break
                self.assertEqual((await turn.result()).status, 'cancelled')
                with self.assertRaisesRegex(ValueError, 'body'):
                    async with await session.start('wait'):
                        raise ValueError('body')
                self.assertEqual(session.state.status, 'idle')
            self.assertEqual(session.state.status, 'closed')
        self.assertTrue(agent.closed)

    async def test_cancel_reader_at_batch_delivery_preserves_unseen_events(self):
        agent = await self.agent()
        session = await agent.session()
        turn = await session.start('burst')
        await turn.result()
        original = turn._handle
        observer = None
        class CancelAtDelivery:
            def next_events(self):
                future = original.next_events()
                future.add_done_callback(lambda _: observer.cancel())
                return future
        turn._handle = CancelAtDelivery()
        observer = asyncio.create_task(turn.next_event())
        with self.assertRaises(asyncio.CancelledError):
            await observer
        turn._handle = original
        _, events, result = await collect(turn)
        self.assertEqual([event.text for event in events if event.text is not None],
                         [str(i) for i in range(120)] + ['burst'])
        self.assertEqual(events[-1].type, 'finished')
        self.assertEqual(result.status, 'completed')

    async def test_properties_request_only_their_own_field(self):
        agent = await self.agent(env={'ACP_TEST_SETTINGS': '1'})
        session = await agent.session()
        original = session._handle
        fields = []
        class FieldsOnly:
            def get(self, field):
                fields.append(field)
                return original.get(field)
            def snapshot(self):
                raise AssertionError('unexpected full snapshot')
        session._handle = FieldsOnly()
        self.assertEqual(session.state.status, 'idle')
        self.assertEqual(fields, ['state'])
        self.assertEqual(session.queue, [])
        self.assertIsNone(session.usage)
        self.assertEqual(session.settings.model.current, 'one')
        self.assertEqual(fields, ['state', 'queue', 'usage', 'settings'])
        session._handle = original

    async def test_cancel_factory_cleans_created_handle(self):
        # Force cancellation just after native start() creates the awaitable.
        agent = await self.agent()
        session = await agent.session()
        original = session._handle
        class CancelFactory:
            def start(self, input, queue, collect_tools, pending):
                future = original.start(input, queue, collect_tools, pending)
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                return future
        session._handle = CancelFactory()
        with self.assertRaises(asyncio.CancelledError):
            await session.start('wait')
        session._handle = original
        self.assertEqual(session.state.status, 'idle')
        self.assertEqual((await session.prompt('after factory cancellation')).text, 'after factory cancellation')

    async def test_setting_confirmation_on_either_side_of_the_response(self):
        for timing in ("before", "after"):
            agent = await self.agent(env={"ACP_TEST_SETTINGS": "1", "ACP_TEST_CONFIG_NOTIFY": timing})
            session = await agent.session()
            await session.set_model("two")
            self.assertEqual(session.models.current, "two")

    async def test_settings_models_and_unsupported_registration(self):
        agent = await self.agent(env={'ACP_TEST_SETTINGS': 'grouped'}, model='two',
                                 thinking_effort='high', approval_mode='yolo')
        session = await agent.session()
        self.assertEqual(session.models.current, 'two')
        self.assertEqual(session.settings.thinking_effort.current, 'high')
        await session.set_model('one')
        await session.set_mode('plan')
        await session.set_approval_mode('ask')
        await session.set_thinking_effort('low')
        await session.set_config('reasoning_effort', 'high')
        self.assertEqual(session.models.current, 'one')
        self.assertEqual(session.settings.mode.current, 'plan')
        self.assertEqual(session.settings.approval_mode.current, 'read-only')
        self.assertEqual(session.settings.thinking_effort.current, 'high')
        with self.assertRaises(SdkError) as error:
            await session.set_model('unlisted')
        self.assertEqual(error.exception.code, 'UnknownModel')
        with self.assertRaises(SdkError) as error:
            await self.agent(models=[{'id': 'custom', 'context_window': 1000}])
        self.assertEqual(error.exception.code, 'Unsupported')

    async def test_auth_and_connection_loss(self):
        agent = await Agent.command(sys.executable, args=[str(FIXTURE)], env={'ACP_TEST_REQUIRE_AUTH': '1'})
        with self.assertRaises(SdkError):
            await agent.session()
        self.assertEqual(agent.authentication.status, 'required')
        await agent.authenticate('agent-login')
        self.assertEqual(agent.authentication.status, 'authenticated')
        session = await agent.session()
        with self.assertRaises(SdkError):
            await session.prompt('crash')
        self.assertEqual(session.state.status, 'closed')
        with self.assertRaises(SdkError) as error:
            await agent.shutdown()
        self.assertEqual(error.exception.code, 'AgentExited')

    async def test_tool_hook_demo_exits_cleanly(self):
        # Only a fresh interpreter exercises shutdown during Python finalization.
        demo = ROOT / "examples" / "tool_hooks.py"
        for args in ([], ["--stream"]):
            proc = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-X", "utf8", str(demo), *args],
                capture_output=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.count("[结束]"), 2)
            self.assertIn("done", proc.stdout)

    async def test_shutdown_reaps_child_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'pid'
            code = f'''import asyncio
from acp_py import Agent
async def main():
    a = await Agent.command({sys.executable!r}, args=[{str(FIXTURE)!r}], env={{'ACP_TEST_PID_FILE': {str(pidfile)!r}}}, on_permission=lambda req: False)
    await a.session()
    await a.shutdown()
    print(a.closed)
asyncio.run(main())
'''
            proc = await asyncio.to_thread(subprocess.run, [sys.executable, '-c', code],
                                           capture_output=True, text=True, timeout=5)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), 'True')
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pidfile.read_text()), 0)


if __name__ == '__main__':
    unittest.main()
