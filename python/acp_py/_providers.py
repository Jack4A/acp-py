"""Preset resolution and process-scoped model configuration."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import tempfile
from typing import Any
from urllib.parse import urlsplit

from ._rpc import SdkError
from ._types import Json

ROOT = Path(__file__).parent
CATALOG: Json = json.loads((ROOT / "agents.json").read_text())
BRIDGE = ROOT / "bridge"
SDK = "0.3.322"


def agents() -> list[dict[str, str]]:
    return [dict(id=k, name=v["name"]) for k, v in CATALOG.items()]


def cache() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return Path(os.environ.get("AGENT_ACP_CACHE_DIR", base / "agent-acp")).absolute()


async def run(args: list[str], env: dict[str, str], timeout: int = 300) -> str:
    try:
        child = await asyncio.create_subprocess_exec(*args, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        raise SdkError(f"cannot start {args[0]}", "Unsupported") from exc
    try:
        out, err = await asyncio.wait_for(child.communicate(), timeout)
    except BaseException:
        if child.returncode is None:
            child.kill()
        await child.wait()
        raise
    if child.returncode:
        raise SdkError(f"{args[0]} failed with status {child.returncode}", "Io")
    return (out or err).decode(errors="replace").strip()


def publish(stage: Path, target: Path) -> None:
    try:
        stage.rename(target)
    except OSError:
        if not target.is_dir():
            raise


async def bridge(offline: bool) -> str:
    home = cache() / f"claude-sdk-{SDK}"
    home.parent.mkdir(parents=True, exist_ok=True)
    manifest = home / "node_modules/@anthropic-ai/claude-agent-sdk/package.json"
    if not manifest.exists():
        with tempfile.TemporaryDirectory(dir=home.parent) as tmp:
            stage = Path(tmp) / "sdk"
            stage.mkdir()
            for name in ("package.json", "package-lock.json"):
                shutil.copyfile(BRIDGE / name, stage / name)
            await run(["npm", "ci", "--omit=dev", "--no-audit", "--no-fund", "--prefix", str(stage)]
                      + (["--offline"] if offline else []), dict(os.environ))
            publish(stage, home)
    if not manifest.exists() or json.loads(manifest.read_text()).get("version") != SDK:
        raise SdkError("Claude SDK cache is incomplete", "Unsupported")
    code = (BRIDGE / "claude.mjs").read_bytes()
    script = home / ("bridge-" + hashlib.sha256(code).hexdigest() + ".mjs")
    if not script.exists():
        with tempfile.TemporaryDirectory(dir=home) as tmp:
            source = Path(tmp) / "bridge.mjs"
            source.write_bytes(code)
            source.replace(script)
    return str(script)


async def resolve(name: str, env: dict[str, str], offline: bool) -> tuple[str, bool]:
    if name not in CATALOG:
        raise SdkError("unknown agent", "InvalidConfig")
    binary = "cursor-agent" if name == "cursor" else name
    found = shutil.which(binary, path=env.get("PATH"))
    if found:
        return found, False
    package = CATALOG[name]["package"]
    if name == "cursor":
        system = platform.system().lower()
        arch = {"aarch64": "arm64", "x86_64": "x64"}.get(platform.machine(), platform.machine())
        if system not in ("linux", "darwin") or arch not in ("arm64", "x64"):
            raise SdkError("unsupported Cursor platform", "Unsupported")
        version = package.split("@")[1]
        dest = cache() / f"cursor-{version}-{system}-{arch}"
        if not (dest / binary).is_file():
            if offline:
                raise SdkError("Cursor is not cached", "Unsupported")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                archive = str(Path(tmp) / "cli.tar.gz")
                folder = Path(tmp) / "extracted"
                folder.mkdir()
                url = f"https://downloads.cursor.com/lab/{version}/{system}/{arch}/agent-cli-package.tar.gz"
                await run(["curl", "-fsSL", "--max-time", "900", "-o", archive, url], env, 920)
                await run(["tar", "-xzf", archive, "--strip-components=1", "-C", str(folder)], env)
                if not (folder / binary).is_file():
                    raise SdkError("missing Cursor executable", "Io")
                publish(folder, dest)
        return str(dest / binary), True
    # Resolve the cached executable once. No package-manager parent for the session.
    probe = """const fs=require('node:fs'),p=require('node:path');
for(const dir of process.env.PATH.split(p.delimiter)){
  const file=p.join(dir,process.argv[1]); if(fs.existsSync(file)){ console.log(fs.realpathSync(file)); process.exit(0); }
} process.exit(1);"""
    args = ["npm", "exec", "--yes", "--package", package]
    for cached in (True, False):
        try:
            launcher = await run(args + (["--offline"] if cached else []) + ["--", "node", "-e", probe, binary], env)
            if Path(launcher).is_absolute() and Path(launcher).is_file():
                return launcher, True
        except SdkError:
            if not cached:
                raise
        if offline:
            break
    raise SdkError(f"{name} is not cached", "Unsupported")


async def install_agent(name: str, offline: bool) -> Json:
    env = dict(os.environ)
    launcher, cached = await resolve(name, env, offline)
    version = await run([launcher, "--version"], env, 30)
    if name == "claude":
        await bridge(offline)
        version += f"; Claude Agent SDK {SDK}"
    return dict(agent=name, version=version, launcher=launcher, cached=cached)


def model_id(config: Json, value: str) -> str:
    if config.get("agent") == "opencode" and config.get("provider") and any(
            m["id"] == value for m in config.get("models", [])):
        return "sdk/" + value
    return value


def toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(json.dumps(k) + " = " + toml(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(toml, value)) + "]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def merge(base: Json, extra: Json) -> None:
    for key, value in extra.items():
        if isinstance(base.get(key), dict) and isinstance(value, dict):
            merge(base[key], value)
        elif isinstance(base.get(key), list) and isinstance(value, list):
            base[key].extend(value)
        else:
            base[key] = value


@dataclass
class Launch:
    env: dict[str, str]
    argv: list[str] = field(default_factory=list)
    temp: tempfile.TemporaryDirectory[str] | None = None

    def cleanup(self) -> None:
        if self.temp:
            self.temp.cleanup()

    def directory(self) -> Path:
        if not self.temp:
            self.temp = tempfile.TemporaryDirectory(prefix="acp-py-")
        return Path(self.temp.name)

    def overlay(self, key: str, original: Path, filename: str, config: Json) -> None:
        folder = self.directory()
        if original.is_dir():
            for entry in original.absolute().iterdir():
                if entry.name != filename:
                    (folder / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        (folder / filename).write_text(json.dumps(config))
        self.env[key] = str(folder)

    def configure(self, config: Json) -> None:
        name, models, provider = config.get("agent"), config.get("models", []), config.get("provider")
        if (models or provider) and name not in ("claude", "opencode", "codex"):
            raise SdkError("agent does not support custom models", "Unsupported")
        if len({m["id"] for m in models}) != len(models) or any(
                not m["id"].strip() or m.get("contextWindow", 1) <= 0 for m in models):
            raise SdkError("invalid model definitions", "InvalidConfig")
        protocols = {"responses": "openai", "messages": "anthropic", "chat-completions": "openai-compatible"}
        key = None
        if provider:
            url = urlsplit(provider["baseUrl"])
            if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                    or url.query or url.fragment or provider["protocol"] not in protocols):
                raise SdkError("invalid provider", "InvalidConfig")
            if ((name == "codex" and provider["protocol"] != "responses") or
                    (name == "claude" and provider["protocol"] != "messages") or
                    (name == "opencode" and not models)):
                raise SdkError("provider incompatible with preset", "Unsupported")
            key = provider.get("apiKeyEnv")
            if "apiKey" in provider:
                if key:
                    raise SdkError("choose apiKey or apiKeyEnv", "InvalidConfig")
                key = "AGENT_ACP_PROVIDER_KEY"
                self.env[key] = provider["apiKey"]
            if key is not None and not self.env.get(key):
                raise SdkError("missing provider key", "InvalidConfig")
        home = Path(self.env.get("HOME", str(Path.home())))
        if name == "claude":
            if config.get("approvalMode") and config.get("mode") not in (None, "build"):
                raise SdkError("Claude combines mode and approval", "InvalidConfig")
            if any("contextWindow" in m for m in models):
                raise SdkError("Claude context window override", "Unsupported")
            original = Path(self.env.get("CLAUDE_CONFIG_DIR", home / ".claude"))
            path = original / "settings.json"
            settings = json.loads(path.read_text()) if path.is_file() else {}
            for k, v in settings.get("env", {}).items():
                if isinstance(v, str):
                    self.env.setdefault(k, v)
            if provider:
                route = {"ANTHROPIC_BASE_URL": provider["baseUrl"]}
                if key:
                    route.update(ANTHROPIC_AUTH_TOKEN=self.env[key], ANTHROPIC_API_KEY="")
                self.env.update(route)
                settings.setdefault("env", {}).update(route)
            if models or provider:
                allowed = settings.setdefault("availableModels", ["default", "sonnet[1m]", "opus[1m]", "haiku"])
                allowed.extend(m["id"] for m in models if m["id"] not in allowed)
                self.overlay("CLAUDE_CONFIG_DIR", original, "settings.json", settings)
        elif name == "opencode" and (models or provider or config.get("model") or config.get("approvalMode")):
            cfg = json.loads(self.env.get("OPENCODE_CONFIG_CONTENT", "{}"))
            approval = config.get("approvalMode")
            if approval:
                if approval not in ("allow", "ask", "deny", "yolo"):
                    raise SdkError("unsupported OpenCode permission policy", "Unsupported")
                cfg.setdefault("permissions", []).append(dict(action="*", resource="*", effect="allow" if approval == "yolo" else approval))
            providers = cfg.setdefault("providers", {})
            if provider:
                if "sdk" in providers:
                    raise SdkError("provider sdk already configured", "InvalidConfig")
                opts = {"baseURL": provider["baseUrl"]}
                if key:
                    opts["apiKey"] = "{env:" + key + "}"
                cfg.setdefault("policies", []).append(dict(action="provider.use", resource="sdk", effect="allow"))
                providers["sdk"] = dict(name="SDK provider", package="aisdk:@ai-sdk/" + protocols[provider["protocol"]],
                                        settings=opts, models={})
            for model in models:
                owner, slug = ("sdk", model["id"]) if provider else model["id"].split("/", 1)
                entry = providers.setdefault(owner, {}).setdefault("models", {}).setdefault(slug, {})
                entry["name"] = model.get("name", model["id"])
                if "contextWindow" in model:
                    entry.setdefault("limit", {})["context"] = model["contextWindow"]
            if config.get("model"):
                cfg["model"] = model_id(config, config["model"])
            if provider:
                root = Path(self.env.get("XDG_CONFIG_HOME", home / ".config"))
                original = Path(self.env.get("OPENCODE_CONFIG_DIR", root / "opencode"))
                path = original / "opencode.json"
                settings = json.loads(path.read_text()) if path.is_file() else {}
                if "provider" in settings:
                    route_info = providers["sdk"]
                    settings["provider"]["sdk"] = dict(name="SDK provider", npm=route_info["package"][6:],
                                                       options=opts, models=route_info["models"])
                    if "enabled_providers" in settings and "sdk" not in settings["enabled_providers"]:
                        settings["enabled_providers"].append("sdk")
                merge(settings, cfg)
                self.overlay("OPENCODE_CONFIG_DIR", original, "opencode.json", settings)
            self.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
        elif name == "codex" and (models or provider or config.get("model")):
            cfg = json.loads(self.env.get("CODEX_CONFIG", "{}"))
            if provider:
                cfg["model_provider"] = self.env["MODEL_PROVIDER"] = "agent-acp"
                item = dict(name="SDK provider", base_url=provider["baseUrl"], wire_api="responses", requires_openai_auth=False)
                if key:
                    item["env_key"] = key
                cfg.setdefault("model_providers", {})["agent-acp"] = item
            if models:
                path = Path(cfg.get("model_catalog_json", Path(self.env.get("CODEX_HOME", home / ".codex")) / "models_cache.json"))
                catalog = json.loads(path.read_text()) if "model_catalog_json" in cfg or (not provider and path.is_file()) else {"models": []}
                for model in models:
                    slug = model["id"]
                    entry = next((m for m in catalog["models"] if m["slug"] == slug), None)
                    if entry is None:
                        entry = dict(slug=slug, base_instructions="Help the user with their coding tasks.",
                                     supported_reasoning_levels=[], shell_type="shell_command", visibility="list",
                                     supported_in_api=True, priority=0, support_verbosity=False,
                                     truncation_policy=dict(mode="tokens", limit=10000), experimental_supported_tools=[])
                        catalog["models"].append(entry)
                    entry["display_name"] = model.get("name", slug)
                    if "contextWindow" in model:
                        entry["context_window"] = model["contextWindow"]
                path = self.directory() / "models.json"
                path.write_text(json.dumps(catalog))
                cfg["model_catalog_json"] = str(path)
            for field_name, value in cfg.items():
                self.argv.extend(["-c", f"{field_name}={toml(value)}"])


async def prepare(config: Json, controls: bool) -> Launch:
    for key in ("hookTimeoutMs", "hookCapacity", "maxToolCalls", "maxToolBytes"):
        if type(config[key]) is not int or not (0 if key.startswith("max") else 1) <= config[key] <= 0xffffffff:
            raise SdkError(f"{key} must be a positive integer or zero for history limits", "InvalidConfig")
    name, exe, offline = config.get("agent"), config.get("executable"), config["offline"]
    if (name is None and not exe) or (name is not None and name not in CATALOG):
        raise SdkError("unknown agent or missing executable", "InvalidConfig")
    if controls and name == "codex":
        raise SdkError("Codex does not support toolHooks v1", "Unsupported")
    launch = Launch({**os.environ, **config.get("env", {})})
    launch.argv = [*CATALOG.get(name or "", {}).get("args", []), *config.get("args", [])]
    try:
        launch.configure(config)
        bundled = name == "claude" and controls and not exe and not launch.argv and not shutil.which("claude", path=launch.env.get("PATH"))
        if not exe and not bundled:
            assert name
            exe, _ = await resolve(name, launch.env, offline)
        if name == "claude":
            spec = None if bundled else dict(executable=exe, args=launch.argv)
            launch.env["AGENT_ACP_CLAUDE_COMMAND"] = json.dumps(spec)
            launch.argv = ["node", await bridge(offline)]
        else:
            launch.argv.insert(0, str(exe))
        return launch
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        launch.cleanup()
        raise SdkError("invalid model or provider configuration", "InvalidConfig") from exc
    except BaseException:
        launch.cleanup()
        raise
