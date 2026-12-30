"""Binding/lifecycle tests against a deterministic ACP peer, not model benchmarks."""
import asyncio
import contextvars
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from acp_py import Agent, SdkError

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
    async def agent(self, **options):
        agent = await Agent.command(sys.executable, args=[str(FIXTURE)], **options)
        self.addAsyncCleanup(agent.shutdown)
        return agent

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
            self.assertEqual(restored.history, [])
            await restored.close()
            loaded = await other.load_session(id, Path(tmp))
            snapshot = loaded.history
            self.assertTrue(any(n["sessionId"] == id and n["update"].get("content", {}).get("text") == "durable"
                                for n in snapshot))
            self.assertEqual((await loaded.prompt("recall")).text, "durable")
            self.assertEqual(loaded.history, snapshot)
            await loaded.close()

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
        native = CountReads(turn._native)
        turn._native = native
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
        # Rust cancellation runs asynchronously; yield until the reader lock drops.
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
        original = turn._native
        observer = None
        class CancelAtDelivery:
            def next_events(self):
                future = original.next_events()
                future.add_done_callback(lambda _: observer.cancel())
                return future
        turn._native = CancelAtDelivery()
        observer = asyncio.create_task(turn.next_event())
        with self.assertRaises(asyncio.CancelledError):
            await observer
        turn._native = original
        _, events, result = await collect(turn)
        self.assertEqual([event.text for event in events if event.text is not None],
                         [str(i) for i in range(120)] + ['burst'])
        self.assertEqual(events[-1].type, 'finished')
        self.assertEqual(result.status, 'completed')

    async def test_properties_request_only_their_own_native_field(self):
        agent = await self.agent(env={'ACP_TEST_SETTINGS': '1'})
        session = await agent.session()
        original = session._native
        fields = []
        class FieldsOnly:
            def get(self, field):
                fields.append(field)
                return original.get(field)
            def snapshot(self):
                raise AssertionError('unexpected full snapshot')
        session._native = FieldsOnly()
        self.assertEqual(session.state.status, 'idle')
        self.assertEqual(fields, ['state'])
        self.assertEqual(session.queue, [])
        self.assertIsNone(session.usage)
        self.assertEqual(session.settings.model.current, 'one')
        self.assertEqual(fields, ['state', 'queue', 'usage', 'settings'])
        session._native = original

    async def test_cancel_factory_cleans_created_handle(self):
        # Force cancellation just after native start() creates the awaitable.
        agent = await self.agent()
        session = await agent.session()
        original = session._native
        class CancelFactory:
            def start(self, input, queue):
                future = original.start(input, queue)
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                return future
        session._native = CancelFactory()
        with self.assertRaises(asyncio.CancelledError):
            await session.start('wait')
        session._native = original
        self.assertEqual(session.state.status, 'idle')
        self.assertEqual((await session.prompt('after factory cancellation')).text, 'after factory cancellation')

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
