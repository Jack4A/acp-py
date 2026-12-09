"""Opt-in real-model acceptance through Python bindings; never part of installation."""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time

from acp_py import Agent


async def main():
    kind = sys.argv[1] if len(sys.argv) > 1 else 'opencode'
    options = json.loads(os.environ.get('ACP_PYTHON_OPTIONS', '{}'))
    root = Path('test-results/python-sdk/real').resolve()
    root.mkdir(parents=True, exist_ok=True)
    cwd = Path(tempfile.mkdtemp(prefix=kind + '-', dir=root))
    report = {'agent': kind, 'status': 'running', 'started_at': datetime.now(timezone.utc).isoformat(), 'cases': {}}
    output = root / (kind + '.json')
    def save():
        output.write_text(json.dumps(report, indent=2) + '\n')
    save()  # Record before any model invocation.
    agent = None
    try:
        nonce = 'PYTHON_SDK_' + secrets.token_hex(8)
        agent = await Agent.spawn(agent=kind, offline=True, **options)
        session = await agent.session(cwd, model=options.get('model'))
        report['runtime'] = agent.info.get('agentInfo')
        report['capabilities'] = agent.capabilities
        report['session_id'] = session.id
        first = await session.prompt(f'Remember exactly {nonce}. Reply exactly ACK {nonce}. Do not use tools.')
        assert nonce in first.text, 'memory seed missing'
        report['cases']['seed'] = {'pass': True, 'stop_reason': first.stop_reason}
        save()
        started = time.perf_counter()
        first_text_ms, chunks, text = None, 0, ''
        async with await session.start('Reply only with the exact code I asked you to remember. Do not use tools.') as turn:
            async for event in turn:
                if event.text:
                    if first_text_ms is None:
                        first_text_ms = (time.perf_counter() - started) * 1000
                    chunks += 1
                    text += event.text
            assert (await turn.result()).status == 'completed'
        assert nonce in text and chunks > 0, 'streaming or memory missing'
        report['cases']['streaming_multi_turn'] = {'pass': True, 'chunks': chunks,
            'first_text_ms': first_text_ms, 'elapsed_ms': (time.perf_counter() - started) * 1000}
        id = session.id
        await agent.shutdown()
        save()
        agent = await Agent.spawn(agent=kind, offline=True, **options)
        restored = await agent.resume(id, cwd, model=options.get('model'))
        recalled = await restored.prompt('Reply only with the exact code I asked you to remember. Do not use tools.')
        assert restored.id == id and nonce in recalled.text, 'cold resume memory missing'
        report['cases']['cold_resume'] = {'pass': True, 'same_id': True, 'stop_reason': recalled.stop_reason}
        report['status'] = 'passed'
    except BaseException as error:
        report['status'] = 'failed'
        report['error'] = {'type': type(error).__name__, 'code': getattr(error, 'code', None), 'message': str(error)}
        raise
    finally:
        if agent is not None:
            try:
                await agent.shutdown()
            except Exception as error:
                report['status'] = 'failed'
                report['shutdown_error'] = str(error)
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        save()
        print(json.dumps(report))


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 180))
