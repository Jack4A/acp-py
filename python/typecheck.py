"""Compile-time example, not executed by mypy."""
from acp_rs import Agent, Event, Interaction, Json, Reply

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
        for item in agent.pending_interactions:
            interaction: Interaction = item
            print(interaction.type)
