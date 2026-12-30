"""Default is passive. --check runs initialize. --prompt EDITION creates one session and uses quota."""
import asyncio
import json
import os
import sys
import tempfile

from acp_py import Agent, SdkError


async def check(edition, options):
    report = {"edition": edition}
    agent = None
    try:
        runtime = await Agent.resolve(edition, application_dirs=["/Applications"], path_dirs=[])
        report.update(source=runtime["source"], protocol=runtime["protocol"])
        if "--prompt" in sys.argv or "--check" in sys.argv:
            report["version"] = (await Agent.probe(runtime, level="version"))["version"]
            agent = await Agent.from_runtime(runtime, **options, offline=True, env={"NO_OPEN_BROWSER": "1"})
            report["initialize"] = agent.info["protocolVersion"]
            if "--prompt" in sys.argv:
                with tempfile.TemporaryDirectory() as cwd:
                    session = await agent.session(cwd)
                    report["session"] = True
                    reply = await asyncio.wait_for(session.prompt(
                        "Reply with exactly ACP_OK. Do not use tools, inspect the system, or read or modify any files."
                    ), 75)
                    report["passed"] = reply.text.strip() == "ACP_OK" and reply.stop_reason == "end_turn"
                    if agent.capabilities["close"]:
                        await session.close()
    except SdkError as error:
        report["error"] = error.code
        if error.code == "Rpc":
            report["rpcCode"] = error.details["Rpc"]["code"]
        if agent:
            report["authentication"] = agent.authentication.status
    except asyncio.TimeoutError:
        report["error"] = "timeout"
    finally:
        if agent:
            await agent.shutdown()
            report["shutdown"] = agent.closed
    print(json.dumps(report), flush=True)
    return "error" not in report and report.get("passed", True)


async def main():
    editions = ("chatgpt", "qoder", "qoder-work")
    options = {}
    if "--prompt" in sys.argv:
        if len(sys.argv) != 3 or sys.argv[1] != "--prompt" or sys.argv[2] not in editions:
            sys.exit("Specify one edition after --prompt")
        editions = (sys.argv[2],)
        if sys.argv[2] == "chatgpt":
            model = os.getenv("ACP_SMOKE_MODEL", "").strip()
            effort = os.getenv("ACP_SMOKE_EFFORT", "low")
            if not model or effort not in ("none", "minimal", "low"):
                sys.exit("Set ACP_SMOKE_MODEL to a low-cost model ID and ACP_SMOKE_EFFORT to none, minimal or low")
            options.update(model=model, thinking_effort=effort)
    return all([await check(app, options) for app in editions])


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
