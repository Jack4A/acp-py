"""Compile-time example, not executed by mypy."""
from acp_py import Agent, Event, Interaction, Json, Reply

async def main() -> None:
    async def permission(request: Json) -> bool:
        return False

    async with await Agent.codex(on_permission=permission, thinking_effort='high') as agent:
        session = await agent.session(queue_capacity=3)
        reply: Reply = await session.prompt('Inspect this repository')
        print(reply.text)
        async with await session.start('Summarize findings') as turn:
            async for event in turn:
                typed: Event = event
                print(typed.text)
            print((await turn.result()).status)
        restored = await agent.resume(session.id)
        await restored.set_model('model-id')
        print(restored.settings.model)
        await restored.close()
        if agent.capabilities["history"]:
            loaded = await agent.load_session(session.id)
            updates: list[Json] = loaded.history
            for update in updates:
                print(update["sessionId"], update["update"]["sessionUpdate"])
            await loaded.close()
        for item in agent.pending_interactions:
            interaction: Interaction = item
            print(interaction.type)


async def desktop_example() -> None:
    found = await Agent.discover(path_dirs=[])
    selected = await Agent.resolve("chatgpt", preference="desktopOnly")
    report = await Agent.probe(selected, level="initialize")
    if report["status"] == "ok" and found["runtimes"]:
        async with await Agent.from_runtime(selected, offline=True) as agent:
            print(report["capabilities"], agent.info)


async def extended_desktop(port: int, cwd: str, model_id: str, user_token: str) -> None:
    runtime = await Agent.resolve("qwenwork-cn")
    async with await Agent.from_runtime(runtime, transport="stream-json") as qwen:
        print(qwen.capabilities)
    async with await Agent.kimi_desktop(port=port, cwd=cwd) as kimi:
        print(kimi.capabilities)
    async with await Agent.doubao_work(model_id=model_id, env={"ACP_DOUBAO_USER_ACCESS_TOKEN": user_token}) as doubao:
        print(doubao.capabilities)
    print((await Agent.resolve("dsh", preference="cliOnly"))["variant"])


async def provider_example(config: str) -> None:
    async with await Agent.qwen(opencode_provider="local/test", opencode_config=config, offline=True) as agent:
        print(agent.info)


async def connect_installed() -> None:
    async with await Agent.connect("kimi", preference="desktopOnly", transport="kap", cwd="/tmp") as agent:
        if agent.route:
            print(agent.route["source"])


async def desktop_controls(cwd: str) -> None:
    async with await Agent.connect("workbuddy", transport="desktop", auto_start=True, cwd=cwd) as agent:
        session = await agent.resume("id", cwd)
        async for page in session.workbuddy_history():
            print([row["id"] for row in page])
        await session.workbuddy({"action": "catalog", "section": "files"})
        await session.workbuddy({"action": "document", "section": "files", "id": "file"})


async def check_doubao_desktop(cwd: str) -> None:
    found = await Agent.discover()
    print([service["protocol"] for service in found["desktopServices"]])
    async with await Agent.doubao_desktop(cwd=cwd, auto_start=False) as desktop:
        print(desktop.route)
    async with await Agent.connect("doubao-work", transport="doubao-desktop", cwd=cwd) as direct:
        print(direct.authentication.status)
