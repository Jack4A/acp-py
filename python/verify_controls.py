"""Opt-in OpenCode permission/FIFO/cancel acceptance in a temporary workspace."""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from acp_py import Agent


async def collect(turn):
    text = ''.join([event.text or '' async for event in turn])
    return text, await turn.result()


async def main():
    root = Path('test-results/python-sdk/real').resolve()
    root.mkdir(parents=True, exist_ok=True)
    cwd = Path(tempfile.mkdtemp(prefix='opencode-controls-', dir=root))
    report = {'agent': 'opencode', 'status': 'running', 'started_at': datetime.now(timezone.utc).isoformat(), 'cases': {}}
    output = root / 'opencode-controls.json'
    def save():
        output.write_text(json.dumps(report, indent=2) + '\n')
    save()
    phase = 'queue'
    entered = asyncio.Event()
    answer = asyncio.Future()
    async def permission(request):
        if phase == 'queue':
            return True
        entered.set()
        return await answer
    options = json.loads(os.environ.get('ACP_PYTHON_OPTIONS', '{}'))
    env = {**options.pop('env', {}), 'OPENCODE_CONFIG_CONTENT': json.dumps({'permission': {'*': 'ask'}})}
    agent = None
    try:
        agent = await Agent.opencode(offline=True, env=env, on_permission=permission, **options)
        session = await agent.session(cwd)
        first = await session.start('Use the bash tool to run exactly: printf STARTED > started.txt; sleep 3; printf FIRST_DONE . Then reply FIRST_DONE. No other tools.')
        first_collect = asyncio.create_task(collect(first))
        async def wait_started():
            while not (cwd / 'started.txt').exists():
                if first_collect.done():
                    await first_collect
                    raise AssertionError('model did not run the requested shell command')
                await asyncio.sleep(0.02)
        await asyncio.wait_for(wait_started(), 40)
        queued = await session.enqueue('Reply exactly SECOND_DONE. Do not use tools.')
        assert queued.id in session.queue and not first_collect.done(), 'input did not queue behind live work'
        text, result = await first_collect
        assert result.status == 'completed' and 'FIRST_DONE' in text
        text, result = await collect(queued)
        assert result.status == 'completed' and 'SECOND_DONE' in text
        report['cases']['queue'] = {'pass': True, 'queued_behind_live_shell': True}
        save()
        phase = 'cancel'
        turn = await session.start('Use the bash tool to run exactly: printf SHOULD_NOT_EXIST > cancelled.txt . No other tools. Then say done.')
        await asyncio.wait_for(entered.wait(), 40)
        assert session.state.status == 'waiting' and session.pending_interactions
        followup = await session.enqueue('Do not run this queued followup.')
        await turn.cancel()
        assert (await turn.result()).status == 'cancelled'
        assert (await followup.result()).status == 'not_started'
        assert not session.pending_interactions
        if not answer.done():
            answer.set_result(True)
        await asyncio.sleep(0.15)
        assert not (cwd / 'cancelled.txt').exists(), 'late answer authorized a cancelled write'
        phase = 'queue'
        continued = await session.prompt('Reply exactly CONTINUED. Do not use tools.')
        assert 'CONTINUED' in continued.text
        report['cases']['permission_cancel'] = {'pass': True, 'observed_waiting': True,
            'pending_cleared': True, 'queued_not_started': True, 'late_answer_did_not_write': True,
            'same_session_continued': True}
        report['status'] = 'passed'
    except BaseException as error:
        report['status'] = 'failed'
        report['error'] = {'type': type(error).__name__, 'message': str(error)}
        raise
    finally:
        if agent is not None:
            await agent.shutdown()
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        save()
        print(json.dumps(report))


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 150))
