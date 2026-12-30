"""Deterministic tests using an isolated, deliberately unauthenticated launcher."""
from pathlib import Path
import sys
import tempfile
import unittest

from acp_py import Agent, SdkError

FIXTURE = Path(__file__).resolve().parents[2] / "tests/support/agent.py"


class DesktopTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_selection_and_authentication(self):
        with tempfile.TemporaryDirectory(prefix="acp 桌面 ") as directory:
            root = Path(directory)
            app = root / "QoderWork.app/Contents/Resources/bin/qodercli"
            app.parent.mkdir(parents=True)
            log = root / "calls"
            app.write_text(f"""#!/bin/sh
set -eu
echo "$*" >> "{log}"
if [ "$*" = --version ]; then echo test-bridge 1.2.3; exit 0; fi
test "$*" = --acp
export ACP_TEST_REQUIRE_AUTH=1
exec "{sys.executable}" "{FIXTURE}"
""")
            app.chmod(0o755)
            independent = root / "qodercli"
            independent.write_text("#!/bin/sh\nexit 91\n")
            independent.chmod(0o755)
            search = {"application_dirs": [directory], "path_dirs": [directory]}
            found = await Agent.discover(**search)
            self.assertEqual(len(Agent.available()), 8)
            self.assertEqual([(r["edition"], r["source"]) for r in found["runtimes"]],
                             [("qoder-work", "desktop"), ("qoder", "path")])
            runtime = await Agent.resolve("qoder-work", **search)
            self.assertEqual(runtime, found["runtimes"][0])
            self.assertFalse(log.exists())
            self.assertEqual((await Agent.probe(runtime, level="version"))["version"], "1.2.3")
            report = await Agent.probe(runtime, level="session", cwd=root)
            self.assertEqual(report["protocolVersion"], 1)
            self.assertTrue(report["capabilities"]["resume"])
            self.assertEqual((report["authentication"], report["status"], report["rpcCode"]),
                             ("required", "authRequired", -32000))
            self.assertEqual(report["execution"], "unknown")
            async with await Agent.from_runtime(runtime, offline=True) as agent:
                self.assertEqual(agent.info["protocolVersion"], 1)
            async with await Agent.connect("qoder-work", **search) as auto:
                self.assertEqual(auto.route, dict(edition="qoder-work", source="bundled",
                                                  protocol="acp", runtimeId=runtime["id"], login="native"))
                with self.assertRaises(SdkError):
                    await auto.session(root)
                self.assertEqual(auto.authentication.status, "required")
                await auto.authenticate("agent-login")
                for _ in range(2):
                    await (await auto.session(root)).close()
            with self.assertRaises(SdkError):
                await Agent.connect("qoder-work", executable="other", **search)
            with self.assertRaises(SdkError):
                await Agent.from_runtime(runtime, executable="other")
            with self.assertRaises(SdkError):
                await Agent.from_runtime({**runtime, "edition": "qoder"})
            app.unlink()
            with self.assertRaises(SdkError) as stale:
                await Agent.from_runtime(runtime)
            self.assertEqual(stale.exception.code, "InvalidConfig")
            with self.assertRaises(SdkError):
                await Agent.resolve("qoder-work", preference="preferDesktop", **search)
            cli = await Agent.resolve("qoder", preference="preferDesktop", **search)
            self.assertEqual(cli["source"], "path")
            self.assertEqual(log.read_text(), "--version\n--acp\n--acp\n--acp\n")

    @unittest.skipIf(sys.platform == 'win32', 'POSIX test executable')
    async def test_opencode_provider(self):
        import json
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "opencode.json"
            data = {"providers":{"test":{"package":"aisdk:@ai-sdk/openai-compatible",
                    "settings":{"baseURL":"http://127.0.0.1:1234/v1","apiKey":"{env:LOCAL_KEY}"},
                    "models":{"small":{}}}}}
            path.write_text(json.dumps(data))
            exe = root / "qwen"
            exe.write_text('#!/bin/sh\nset -eu\ntest "$OPENAI_MODEL" = small\n'
                           'test "$OPENAI_API_KEY" = dummy\nexec python3 "' + str(FIXTURE) + '"\n')
            exe.chmod(0o755)
            opts = dict(opencode_config=path, opencode_provider="test/small",
                        executable=str(exe), env={"LOCAL_KEY":"dummy"})
            async with await Agent.qwen(**opts) as agent:
                self.assertEqual(agent.info["protocolVersion"], 1)
            with self.assertRaises(SdkError) as caught:
                await Agent.cursor(**opts)
            self.assertEqual(caught.exception.code, "Unsupported")
            self.assertEqual(json.loads(path.read_text()), data)
