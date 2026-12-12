// Thin host adapter over the official Claude Agent SDK. No ACP SDK imports.
import { randomUUID } from 'node:crypto';
import { promisify } from 'node:util';
import { execFile, spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { once } from 'node:events';
import { pathToFileURL } from 'node:url';

const SDK_VERSION = '0.3.322';
const unsupported = message => Object.assign(new Error(message), { code: -32601 });
export class Input {
  values = []; waiting = null; closed = false;
  push(value) {
    if (this.closed) throw new Error('SDK input closed');
    if (this.waiting) { const wake = this.waiting; this.waiting = null; wake({ value, done: false }); }
    else if (this.values.length < 32) this.values.push(value);
    else throw new Error('SDK input buffer full');
  }
  close() {
    this.closed = true; this.values = [];
    this.waiting?.({ done: true }); this.waiting = null;
  }
  [Symbol.asyncIterator]() { return this; }
  next() {
    if (this.values.length) return Promise.resolve({ value: this.values.shift(), done: false });
    if (this.closed) return Promise.resolve({ done: true });
    return new Promise(resolve => { this.waiting = resolve; });
  }
}
const selection = (id, currentValue, options) => ({ id, name: id,
  category: id === 'model' ? 'model' : id === 'effort' ? 'thought_level' : 'mode',
  type: 'select', currentValue, options: options.map(v => typeof v === 'string' ? { value: v, name: v } : v) });
const content = blocks => blocks.map(block => {
  if (block.type === 'text') return { type: 'text', text: block.text };
  if (block.type === 'image') return { type: 'image', source: { type: 'base64', data: block.data, media_type: block.mimeType } };
  if (block.type === 'resource_link') return { type: 'text', text: block.uri };
  if (block.type === 'resource' && typeof block.resource?.text === 'string') return { type: 'text', text: block.resource.text };
  throw unsupported(`Claude input block ${block.type}`);
});

// SDK 0.3.322 ships Claude Code 2.1.322. Require that baseline for both
// updatedToolOutput and blocking matcher failures on external launchers.
export async function negotiateHooks(request, native) {
  if (request?.version !== 1 || !(request.before || request.after)) return null;
  if (native) {
    try {
      const { stdout } = await promisify(execFile)(native.executable, [...native.args, '--version'],
        { timeout: 5000, maxBuffer: 4096 });
      const match = /^(\d+)\.(\d+)\.(\d+)\b/.exec(stdout.trim());
      if (!match) return null;
      const [major, minor, patch] = match.slice(1).map(Number);
      if (major < 2 || (major === 2 && (minor < 1 || (minor === 1 && patch < 322)))) return null;
    } catch { return null; }
  }
  return { version: 1, before: request.before === true, after: request.after === true,
    timeoutMs: request.timeoutMs };
}

export class Session {
  active = null; q = null; input = null; openInputs = 0; hosts = new Set(); children = new Set();
  model = 'default'; mode = 'default'; effort = 'medium'; models = []; resume = false;
  streamed = false; messageId = null; lastState = null; owedIdles = 0;
  constructor({ id, cwd, query, send, ask, native, toolHooks, mcpServers = [] }) {
    Object.assign(this, { id, cwd, query, send, ask, native, toolHooks, mcpServers });
  }
  update(update) { return this.send({ jsonrpc: '2.0', method: 'session/update', params: { sessionId: this.id, update } }); }
  async startQuery() {
    if (this.q) return;
    const input = new Input();
    const options = {
      cwd: this.cwd, permissionMode: this.mode, allowDangerouslySkipPermissions: true,
      includePartialMessages: true, settingSources: ['user', 'project', 'local'],
      env: { ...process.env, CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS: '1' },
      extraArgs: { 'replay-user-messages': null },
      canUseTool: (tool, value, ctx) => this.permission(tool, value, ctx),
      stderr: data => process.stderr.write(data),
      ...(this.resume ? { resume: this.id } : { sessionId: this.id }),
      ...(this.model !== 'default' ? { model: this.model } : {}),
    };
    if (this.toolHooks) {
      const matcher = before => [{ onFailure: 'block',
        timeout: Math.ceil(this.toolHooks.timeoutMs / 1000) + 5,
        hooks: [(data, id, ctx) => this.decideTool(before, data, id, ctx.signal)] }];
      options.hooks = {};
      if (this.toolHooks.before) options.hooks.PreToolUse = matcher(true);
      if (this.toolHooks.after) options.hooks.PostToolUse = matcher(false);
    }
    if (this.native) {
      // Supported SDK process hook preserves existing CLI paths/npm launchers.
      // The SDK still owns all CLI flags, framing and control requests.
      options.pathToClaudeCodeExecutable = this.native.executable;
      options.spawnClaudeCodeProcess = opts => {
        const args = opts.args[0] === this.native.executable ? opts.args.slice(1) : opts.args;
        const child = spawn(this.native.executable, [...this.native.args, ...args], {
          cwd: opts.cwd, env: opts.env, signal: opts.signal, stdio: ['pipe', 'pipe', 'pipe'],
        });
        this.children.add(child);
        child.once('exit', () => this.children.delete(child));
        return child;
      };
    }
    if (this.mcpServers.length) {
      options.mcpServers = Object.fromEntries(this.mcpServers.map(server => {
        const { name, ...config } = server;
        if (config.type === 'http' || config.type === 'sse') {
          config.headers = Object.fromEntries((config.headers ?? []).map(h => [h.name, h.value]));
        } else {
          config.env = Object.fromEntries((config.env ?? []).map(e => [e.name, e.value]));
        }
        return [name, config];
      }));
    }
    this.input = input;
    const q = this.query({ prompt: input, options }); this.q = q;
    // Start consuming before initialization: SDK callbacks must never block setup.
    this.consumer = this.consume(q);
    try {
      const init = await q.initializationResult();
      this.models = init.models ?? await q.supportedModels();
      try {
        const home = process.env.CLAUDE_CONFIG_DIR;
        if (home) {
          const settings = JSON.parse(await readFile(`${home}/settings.json`, 'utf8'));
          for (const value of settings.availableModels ?? []) {
            if (!this.models.some(m => m.value === value)) this.models.push({ value, displayName: value });
          }
        }
      } catch { /* no custom model catalog */ }
      if (this.resume && this.effort !== 'medium') await q.applyFlagSettings({ effortLevel: this.effort });
      await this.update({ sessionUpdate: 'available_commands_update', availableCommands: [
        { name: 'compact', description: 'Claude Agent SDK native context compaction' },
      ] });
    } catch (error) { await this.closeQuery(); throw error; }
  }
  config() {
    const info = this.models.find(m => m.value === this.model);
    const models = this.models.map(m => ({ value: m.value, name: m.displayName ?? m.value }));
    if (!models.some(m => m.value === this.model)) models.push({ value: this.model, name: this.model });
    const modes = ['default', 'acceptEdits', 'plan', 'bypassPermissions'];
    if (info?.supportsAutoMode) modes.push('auto');
    const configOptions = [selection('model', this.model, models), selection('mode', this.mode, modes)];
    if (info?.supportsEffort) configOptions.push(selection('effort', this.effort, info.supportedEffortLevels ?? ['low', 'medium', 'high']));
    return { sessionId: this.id, configOptions };
  }
  async configure(key, value) {
    await this.startQuery();
    if (key === 'model') { await this.q.setModel(value); this.model = value; }
    else if (key === 'mode') { await this.q.setPermissionMode(value); this.mode = value; }
    else if (key === 'effort') { await this.q.applyFlagSettings({ effortLevel: value }); this.effort = value; }
    else throw unsupported(`Claude setting ${key}`);
    return this.config();
  }
  async prompt(blocks, turnId) {
    const converted = content(blocks);
    await this.startQuery();
    if (this.active) throw new Error('Claude session is busy');
    const promise = new Promise((resolve, reject) => {
      this.active = { turnId, resolve, reject, cancelled: false, ids: new Set(), echoes: new Set(), candidate: null, awaitingResult: false };
    });
    this.active.done = promise;
    this.streamed = false;
    try { this.input.push(this.message(converted)); }
    catch (error) { this.fail(error); }
    return promise;
  }
  message(blocks, extra = {}) {
    return { type: 'user', uuid: randomUUID(), session_id: this.id,
      parent_tool_use_id: null, message: { role: 'user', content: blocks }, ...extra };
  }
  steer(blocks) {
    const t = this.active;
    if (!t || t.cancelled) return { outcome: 'promptRequired', reason: 'noRunningTurn' };
    const message = this.message(content(blocks), { priority: this.openInputs ? 'later' : 'now' });
    // Register before pushing: the CLI may emit an interrupted-cycle result immediately.
    t.ids.add(message.uuid); t.echoes.add(message.uuid);
    try { this.input.push(message); }
    catch (error) { t.ids.delete(message.uuid); t.echoes.delete(message.uuid); throw error; }
    return { outcome: 'injected', messageId: message.uuid, priority: message.priority };
  }
  finish(native) {
    const t = this.active; if (!t) return;
    this.active = null;
    if (t.cancelled) t.resolve({ stopReason: 'cancelled', native });
    else if (t.resultHookFailed) t.reject(new Error('Tool result hook failed or was cancelled'));
    else if (native.is_error) t.reject(Object.assign(new Error(native.result ?? native.errors?.join('; ') ?? 'Claude SDK turn failed'), {
      code: /not logged in/i.test(native.result ?? '') ? -32000 : -32603, data: native,
    }));
    else t.resolve({ stopReason: 'end_turn', native });
  }
  fail(error) { const t = this.active; this.active = null; t?.reject(error); }
  async event(v) {
    const t = this.active;
    if (process.env.AGENT_ACP_CLAUDE_DEBUG) process.stderr.write(`[claude-sdk event] ${JSON.stringify({type:v.type,subtype:v.subtype,state:v.state,uuid:v.uuid,answers:v.user_message_uuids,cancelled:t?.cancelled})}\n`);
    if (v.type === 'user') {
      if (t?.echoes.delete(v.uuid)) t.awaitingResult = true;
      for (const block of v.message?.content ?? []) {
        if (block.type === 'tool_result') await this.update({ sessionUpdate: 'tool_call_update', toolCallId: block.tool_use_id,
          status: block.is_error ? 'failed' : 'completed', rawOutput: block.content });
      }
    } else if (v.type === 'result') {
      this.streamed = false;
      if (!t) { this.owedIdles++; return; }
      if (t.cancelled) { t.cancelEvidence?.resolve(v); return; }
      if (t.ids.size) {
        t.candidate = v; t.awaitingResult = false;
        const answered = new Set([...(v.user_message_uuids ?? []), v.user_message_uuid]);
        for (const id of answered) t.echoes.delete(id);
        if (t.echoes.size || ![...t.ids].some(id => answered.has(id))) return;
      }
      this.owedIdles++;
      this.finish(v);
    } else if (v.type === 'system' && v.subtype === 'session_state_changed') {
      if (v.state === 'running' && this.lastState !== 'running') this.owedIdles = 0;
      this.lastState = v.state;
      if (v.state === 'idle') {
        if (t?.cancelled) t.cancelEvidence?.resolve(v);
        else if (this.owedIdles) this.owedIdles--;
        else if (t?.ids.size && t.candidate && !t.echoes.size && !t.awaitingResult) this.finish(t.candidate);
      }
      await this.update({ sessionUpdate: 'native_event', event: v });
    } else if (v.type === 'stream_event') {
      const event = v.event;
      if (event.type === 'message_start') { this.messageId = event.message?.id; this.streamed = false; }
      if (event.type === 'content_block_delta') {
        const delta = event.delta;
        const text = delta.type === 'text_delta' ? delta.text : delta.thinking;
        if (typeof text === 'string') {
          if (delta.type === 'text_delta') this.streamed = true;
          await this.update({ sessionUpdate: delta.type === 'text_delta' ? 'agent_message_chunk' : 'agent_thought_chunk',
            messageId: this.messageId, content: { type: 'text', text } });
        }
      }
    } else if (v.type === 'assistant') {
      for (const block of v.message?.content ?? []) {
        if (block.type === 'text' && !this.streamed) await this.update({ sessionUpdate: 'agent_message_chunk',
          messageId: v.message.id, content: { type: 'text', text: block.text } });
        if (block.type === 'tool_use') await this.update({ sessionUpdate: 'tool_call', toolCallId: block.id,
          name: block.name, title: block.name, kind: ['Write', 'Edit'].includes(block.name) ? 'edit' : block.name === 'Read' ? 'read' : 'execute',
          status: 'in_progress', rawInput: block.input });
      }
    } else if (v.type === 'system' && v.subtype === 'compact_boundary') {
      await this.update({ sessionUpdate: 'compaction_update', compactionId: v.uuid, status: 'completed', native: v });
    } else await this.update({ sessionUpdate: 'native_event', event: v });
  }
  async consume(q) {
    try { for await (const message of q) { if (this.q !== q) break; await this.event(message); } }
    catch (error) { if (this.q === q) { if (this.active?.cancelEvidence) this.active.cancelEvidence.reject(error); else this.fail(error); } }
    finally { if (this.q === q) { this.q = null; this.resume = true; this.input?.close(); if (this.active?.cancelEvidence) this.active.cancelEvidence.reject(new Error('Claude SDK stream ended')); else this.fail(new Error('Claude SDK stream ended')); } }
  }
  async decideTool(before, data, id, signal) {
    const turn = this.active;
    const deny = reason => ({ hookSpecificOutput: { hookEventName: 'PreToolUse',
      permissionDecision: 'deny', permissionDecisionReason: reason } });
    const fail = () => {
      if (before) return deny('Tool hook failed or was cancelled');
      // The CLI can emit a successful, empty result when a hook stops the loop.
      // Wait for that terminal event, then surface a failed turn to the host.
      if (turn) turn.resultHookFailed = true;
      return { continue: false, stopReason: 'Tool result hook failed or was cancelled' };
    };
    if (!turn?.turnId || turn.cancelled || signal?.aborted) return fail();
    this.openInputs++;
    try {
      const decision = await this.ask(this, before ? '_session/before_tool' : '_session/after_tool', {
        sessionId: this.id, turnId: turn.turnId, toolCallId: data.tool_use_id ?? id, name: data.tool_name,
        input: data.tool_input, ...(!before && { output: data.tool_response }),
      }, signal);
      if (this.active !== turn || turn.cancelled || signal?.aborted) return fail();
      if (decision?.action === 'continue') return {};
      if (before && decision?.action === 'deny' && typeof decision.reason === 'string') return deny(decision.reason);
      if (before && decision?.action === 'replace_input' && decision.input &&
          typeof decision.input === 'object' && !Array.isArray(decision.input)) {
        // Do not supply an allow decision. Native permission checks still apply.
        return { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: decision.input } };
      }
      if (!before && decision?.action === 'replace_output' && Object.hasOwn(decision, 'output')) {
        return { hookSpecificOutput: { hookEventName: 'PostToolUse', updatedToolOutput: decision.output } };
      }
      return fail();
    } catch { return fail(); }
    finally { this.openInputs--; }
  }
  async permission(tool, value, ctx) {
    const question = tool === 'AskUserQuestion';
    this.openInputs++;
    try {
      let response;
      if (question) {
        const properties = Object.fromEntries((value.questions ?? []).map(q => [q.question, {
          type: 'string', enum: (q.options ?? []).map(o => o.label),
        }]));
        response = await this.ask(this, 'elicitation/create', { sessionId: this.id, mode: 'form',
          message: 'Claude requests input', requestedSchema: { type: 'object', properties } }, ctx.signal);
        if (response?.action === 'accept') return { behavior: 'allow', updatedInput: { ...value, answers: response.content } };
      } else {
        response = await this.ask(this, 'session/request_permission', { sessionId: this.id,
          toolCall: { toolCallId: ctx.toolUseID ?? randomUUID(), title: tool, kind: 'execute', status: 'pending', rawInput: value },
          options: [{ optionId: 'allow', name: 'Allow once', kind: 'allow_once' }, { optionId: 'reject', name: 'Reject once', kind: 'reject_once' }],
        }, ctx.signal);
        if (response?.outcome?.optionId === 'allow') return { behavior: 'allow', updatedInput: value };
      }
      return { behavior: 'deny', message: 'Rejected by host' };
    } finally { this.openInputs--; }
  }
  cancel() {
    const turn = this.active;
    if (!turn) return Promise.resolve({});
    return turn.cancelling ??= this.cancelTurn(turn);
  }
  async cancelTurn(turn) {
    turn.cancelled = true;
    const q = this.q;
    const terminal = new Promise((resolve, reject) => { turn.cancelEvidence = { resolve, reject }; });
    try {
      const [, native] = await Promise.all([q.interrupt(), terminal]);
      // The native terminal event proves cancellation, but don't publish it to
      // Rust until the SDK query and its queued steer input have been closed.
      // Otherwise the next prompt can race this cleanup and get closed with it.
      await this.closeQuery(q);
      if (this.active === turn) this.finish(native);
    } catch (error) {
      await this.closeQuery(q);
      if (this.active === turn) this.fail(error);
      throw error;
    }
    return {};
  }
  async close() {
    await this.closeQuery();
    this.fail(new Error('Claude session closed'));
  }
  async closeQuery(q = this.q) {
    if (!q || this.q !== q) return;
    this.q = null; this.input?.close(); this.resume = true;
    for (const cancel of this.hosts) cancel();
    q.close();
    await this.consumer;
    // Custom SDK process hook children remain in the bridge's process group.
    // Reap them before acknowledging close/shutdown.
    await Promise.all([...this.children].map(async child => {
      if (child.exitCode !== null || child.signalCode !== null) return;
      const exited = once(child, 'exit'); child.kill('SIGTERM'); await exited;
    }));
  }
}

export async function serve(query, native) {
  const sessions = new Map(), pending = new Map();
  let next = 1, stopped = false, toolHooks = null;
  async function send(frame) {
    if (stopped) throw new Error('bridge closed');
    if (!process.stdout.write(`${JSON.stringify(frame)}\n`)) await once(process.stdout, 'drain');
  }
  function ask(session, method, params, signal) {
    return new Promise((resolve, reject) => {
      const id = `sdk-host-${next++}`;
      const cancel = () => { cleanup(); resolve(null); void send({ jsonrpc: '2.0', method: '$/cancel_request', params: { requestId: id } }).catch(() => {}); };
      function cleanup() { pending.delete(id); session.hosts.delete(cancel); signal?.removeEventListener('abort', cancel); }
      pending.set(id, result => { cleanup(); resolve(result); }); session.hosts.add(cancel);
      if (signal?.aborted) { cancel(); return; }
      signal?.addEventListener('abort', cancel, { once: true });
      void send({ jsonrpc: '2.0', id, method, params }).catch(error => { cleanup(); reject(error); });
    });
  }
  async function handle(method, p) {
    if (method === 'initialize') {
      toolHooks = await negotiateHooks(p._meta?.toolHooks, native);
      return { protocolVersion: 1, agentInfo: { name: 'Claude Agent SDK', version: SDK_VERSION },
        agentCapabilities: { sessionCapabilities: { resume: {}, close: {} } }, authMethods: [],
        _meta: { steering: { supported: true }, ...(toolHooks && { toolHooks }) } };
    }
    if (method === '_agent/close') { await Promise.all([...sessions.values()].map(s => s.close())); sessions.clear(); return {}; }
    if (['session/new', 'session/resume'].includes(method)) {
      if (p._meta && Object.keys(p._meta).length) throw unsupported('Claude private ACP metadata');
      const id = p.sessionId ?? randomUUID();
      let session = sessions.get(id);
      if (!session) {
        session = new Session({ id, cwd: p.cwd, query, send, ask, native, toolHooks, mcpServers: p.mcpServers });
        session.resume = method === 'session/resume'; sessions.set(id, session);
        try { await session.startQuery(); } catch (error) { sessions.delete(id); throw error; }
      }
      return session.config();
    }
    const session = sessions.get(p.sessionId);
    if (!session) throw new Error('unknown Claude session');
    switch (method) {
      case 'session/prompt': return session.prompt(p.prompt, p._meta?.toolTurnId);
      case '_session/steering': return session.steer(p.prompt);
      case 'session/set_config_option': return session.configure(p.configId, p.value);
      case 'session/set_mode': return session.configure('mode', p.modeId);
      case 'session/cancel': return session.cancel();
      case 'session/close': await session.close(); sessions.delete(session.id); return {};
      default: throw unsupported(method);
    }
  }
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
  lines.on('line', line => {
    if (Buffer.byteLength(line) > 16 * 1024 * 1024) { process.stdin.destroy(new Error('bridge frame exceeds 16 MiB')); return; }
    let frame;
    try { frame = JSON.parse(line); } catch (error) { process.stderr.write(`${error.message}\n`); return; }
    if (!frame.method) { pending.get(frame.id)?.(frame.result); return; }
    // No awaiting in the input loop: permissions and other sessions keep flowing.
    void Promise.resolve().then(() => handle(frame.method, frame.params ?? {})).then(
      result => frame.id === undefined ? undefined : send({ jsonrpc: '2.0', id: frame.id, result }),
      error => frame.id === undefined ? undefined : send({ jsonrpc: '2.0', id: frame.id,
        error: { code: error.code ?? -32603, message: error.message, data: error.data } }),
    ).catch(error => process.stderr.write(`${error.message}\n`));
  });
  const close = async () => {
    if (stopped) return; stopped = true;
    await Promise.all([...sessions.values()].map(s => s.close()));
  };
  lines.once('close', () => { void close(); });
  process.once('SIGTERM', () => { void close().finally(() => process.exit(0)); });
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { query } = await import('@anthropic-ai/claude-agent-sdk');
  await serve(query, process.env.AGENT_ACP_CLAUDE_COMMAND ? JSON.parse(process.env.AGENT_ACP_CLAUDE_COMMAND) : null);
}
