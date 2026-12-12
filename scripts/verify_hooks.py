"""Check installed agents offline. --live NAME uses the configured model and may incur fees."""
import argparse
import asyncio
from pathlib import Path
import secrets
import tempfile

from acp_py import Agent, Hooks, SdkError


async def check(name, live):
    info = await Agent.install(name, offline=True)
    if not live:
        print(name, "available", info["version"].splitlines()[0])
        return
    hooks = Hooks()
    starts, finishes = [], []

    @hooks.tool_started
    def started(tool):
        starts.append(tool.tool_call_id)

    @hooks.tool_finished
    def finished(tool):
        finishes.append(tool.tool_call_id)

    with tempfile.TemporaryDirectory() as cwd:
        token = secrets.token_hex(8)
        Path(cwd, "sample.txt").write_text(token)
        async with await Agent.spawn(agent=name, offline=True, hooks=hooks, redact_tools=True) as agent:
            session = await agent.session(cwd)
            reply = await session.prompt(
                "Use a read-only tool to read only sample.txt in the working directory. "
                "Reply with its contents. Do not modify files or access other paths.",
                collect_tools=True,
            )
            complete = {t.tool_call_id for t in reply.tool_calls if t.status == "completed"}
            if token not in reply.text or not complete.intersection(starts, finishes):
                raise RuntimeError("no verified read with matching start and finish")
            print(name, "verified", len(complete), "completed")


async def main():
    names = [a["id"] for a in Agent.available()]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", nargs="+", choices=names)
    options = parser.parse_args()
    failures = 0
    for name in options.live or names:
        try:
            await asyncio.wait_for(check(name, bool(options.live)), 90)
        except (SdkError, asyncio.TimeoutError, RuntimeError) as exc:
            print(name, "unverified", getattr(exc, "code", type(exc).__name__))
            failures += 1
    return int(bool(options.live and failures))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
