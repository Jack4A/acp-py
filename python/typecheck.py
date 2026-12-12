"""Compile-time example, not executed by mypy."""
from acp_py import Agent, Event, Hooks, Interaction, Json, Reply, ToolRecord

async def main() -> None:
    async def permission(request: Json) -> bool:
        return False

    hooks = Hooks()

    @hooks.tool_finished
    async def finished(tool: ToolRecord) -> None:
        print(tool.name, tool.status, tool.duration_ms)

    async with await Agent.codex(hooks=hooks, on_permission=permission, thinking_effort='high') as agent:
        session = await agent.session(queue_capacity=3)
        reply: Reply = await session.prompt('Inspect this repository', collect_tools=True)
        print(reply.text)
        async with await session.start('Summarize findings', collect_tools=True) as turn:
            async for event in turn:
                typed: Event = event
                print(typed.text)
            print((await turn.result()).status, turn.tool_calls)
        restored = await agent.resume(session.id)
        await restored.set_model('model-id')
        print(restored.settings.model)
        for item in agent.pending_interactions:
            interaction: Interaction = item
            print(interaction.type)


def decisions() -> Hooks:
    from acp_py import AfterToolDecision, BeforeToolDecision, ToolRequest

    hooks = Hooks()

    @hooks.before_tool
    def before(request: ToolRequest) -> BeforeToolDecision:
        if request.name == "Edit":
            return {"action": "deny", "reason": "read-only"}
        return {"action": "replace_input", "input": request.input}

    @hooks.after_tool
    async def after(request: ToolRequest) -> AfterToolDecision:
        return {"action": "replace_output", "output": request.output}

    return hooks
