"""Opt-in real desktop test. Verify gift quota yourself before either write."""
import asyncio
import os
import sys
from acp_py import Agent


def check(condition):
    if not condition:
        raise RuntimeError("Check the test chat, gift quota, or expected response")


async def main():
    sid = os.environ["DOUBAO_TEST_SESSION"]
    action = sys.argv[1]
    check(sid.startswith("doubao-work:") and action in ("replay", "send", "stop"))
    async with await Agent.doubao_desktop() as app:
        d = app.info["_meta"]["desktop"]
        check(d["signedIn"] and d["ready"] and not d["busy"] and not d["hasDraft"])
        page = await app.list_sessions()
        check(any(r["sessionId"] == sid and r["_meta"]["active"] for r in page["sessions"]))
        if action == "replay":
            session = await app.load_session(sid)
            rows = session.history
            check(rows and all(n["sessionId"] == sid for n in rows))
            print("Python replay", len(rows), " ".join(
                n["update"]["sessionUpdate"][0] + str(len(n["update"]["content"]["text"].split("\n")))
                + ":" + str(len(n["update"]["content"]["text"].encode()))
                for n in rows))
        else:
            check(d["trialLabel"] and sys.argv[2:] == ["--checked-gift-quota"])
            session = await app.resume(sid)
            if action == "send":
                reply = await session.prompt("独立测试，不延续任何前文。仅回复 OKPY8PT，不使用任何工具。")
                check(reply.stop_reason == "end_turn" and reply.text.strip() == "OKPY8PT")
                print("Python matched native reply")
            else:
                turn = await session.start("独立测试，不延续前文。纯文本输出001至200，每行加上中断验证PY，不使用工具。")
                await asyncio.sleep(3.5)
                await turn.cancel()
                result = await turn.result()
                check(result.status == "cancelled" and result.response["_meta"]["desktop"]["interrupted"])
                print("Python confirmed native stop")
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
