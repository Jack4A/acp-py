"""python examples/tool_hooks.py [codex|claude|opencode|...] [--stream]"""
import argparse
import asyncio
import sys
from pathlib import Path

from acp_py import Agent, Hooks, ToolRecord


async def main() -> None:
    parser = argparse.ArgumentParser(description="观察 ACP 工具调用，默认使用本地模拟 Agent")
    parser.add_argument("agent", nargs="?", help="已配置的 Agent，例如 codex")
    parser.add_argument("--stream", action="store_true", help="实时输出正文，不收集历史")
    args = parser.parse_args()

    hooks = Hooks()

    @hooks.tool_started
    def started(tool: ToolRecord) -> None:
        print(f"[开始] {tool.tool_call_id} {tool.name}  参数={tool.input}")

    @hooks.tool_finished
    async def finished(tool: ToolRecord) -> None:
        # 这里可以 await 你的异步日志或指标接口。
        output = tool.output if tool.output is not None else tool.content
        elapsed = f"{tool.duration_ms} ms" if tool.duration_ms is not None else "未知"
        print(f"[结束] {tool.tool_call_id} {tool.status}  耗时={elapsed}  结果={output}")

    if args.agent:
        agent = await Agent.spawn(agent=args.agent, hooks=hooks)
        prompt = "请用文件读取工具读取当前目录的 README.md，用一句话概括项目。"
    else:
        fixture = Path(__file__).resolve().parents[1] / "tests/support/agent.py"
        agent = await Agent.command(sys.executable, args=[str(fixture)], hooks=hooks)
        prompt = "tools"

    async with agent:
        session = await agent.session()
        if args.stream:
            async with await session.start(prompt) as turn:
                async for event in turn:
                    if event.text:
                        print(f"[文本片段] {event.text}", flush=True)
                await turn.result()
            return

        reply = await session.prompt(prompt, collect_tools=True)
        print(f"[回复] {reply.text}")
        print(f"[历史] 共 {len(reply.tool_calls)} 次调用，按首次出现顺序排列")
        for tool in reply.tool_calls:
            print(f"  {tool.tool_call_id} {tool.name} {tool.status}")


if __name__ == "__main__":
    asyncio.run(main())
