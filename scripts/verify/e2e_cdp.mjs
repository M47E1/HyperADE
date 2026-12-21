#!/usr/bin/env node
// Node 22+. Example: node scripts/verify/e2e_cdp.mjs --out-dir dist/smoke --only s2,s3
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readFile, realpath, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join, resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const root = fileURLToPath(new URL('../../', import.meta.url));
const win = process.platform === 'win32';
const { values: args } = parseArgs({ options: {
  'web-dist': { type: 'string', default: join(root, 'packages/web-ui/dist') },
  python: { type: 'string', default: win ? 'python' : 'python3' },
  'out-dir': { type: 'string', default: join(root, 'dist/verify') },
  only: { type: 'string' }, concurrency: { type: 'string', default: '2' },
  headed: { type: 'boolean' }, timeout: { type: 'string', default: '30000' },
  'capture-commander-hero': { type: 'string' }, help: { type: 'boolean' },
} });
const timeout = Number(args.timeout);
const concurrency = Number(args.concurrency);
const dist = resolve(args['web-dist']);
const out = args['out-dir'];
const hero = args['capture-commander-hero'];
const cancelled = new AbortController();
const { signal } = cancelled;
const safe = value => String(value).replace(/[a-f0-9]{32,}/gi, '<redacted>').replaceAll(root, '<repo>/').slice(0, 500);

function findBrowsers() {
  const env = process.env;
  const program = env.ProgramFiles || 'C:\\Program Files';
  const x86 = env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)';
  const installations = (folders, name) => folders.filter(Boolean).map(dir => join(dir, name));
  const paths = [
    env.HYPERADE_E2E_BROWSER,
    ...installations([program, x86, env.LOCALAPPDATA], 'Google/Chrome/Application/chrome.exe'),
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome-stable', '/usr/bin/google-chrome', '/opt/google/chrome/chrome',
    '/usr/bin/chromium', '/usr/bin/chromium-browser', '/snap/bin/chromium',
    ...installations([x86, program, env.LOCALAPPDATA], 'Microsoft/Edge/Application/msedge.exe'),
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/usr/bin/microsoft-edge', '/usr/bin/microsoft-edge-stable', '/opt/microsoft/msedge/msedge',
  ];
  const found = paths.filter(path => path && existsSync(path)).map(path => resolve(path));
  assert(found.length, 'No Chrome/Edge found; set HYPERADE_E2E_BROWSER');
  return [...new Set(found)];
}

// The CLI's --demo disables local setup, Inbox, Rooms, Second Look, extensions and terminals.
// Use the same GatewayServer and real embedded NodeApp, but supply only in-memory demo agents.
// The two other external boundaries are the remote catalog download and OS shell.
const HUB = String.raw`
import argparse, json, sys, threading
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import Mock

p = argparse.ArgumentParser()
p.add_argument("root", type=Path)
p.add_argument("--data-dir", type=Path, required=True)
p.add_argument("--web-dist", required=True)
p.add_argument("--port", type=int, required=True)
p.add_argument("--isolated-token", action="store_true", required=True)
p.add_argument("--catalog", action="store_true")
p.add_argument("--commander-hero", type=json.loads)
args = p.parse_args()
sys.path.insert(0, str(args.root / "scripts"))
from hyperade import add_package_paths
add_package_paths()
from hyperade_hub_gateway import onboarding
from hyperade_hub_gateway.demo import DemoNode
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import create_local_node
from hyperade_hub_gateway.remote import PREFIX, reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_node_agent import terminal
from hyperade_ops_dx import ext_cli
from hyperade_ops_dx.launcher import mint_loopback_ticket

if args.catalog:
    from build_modules import build_modules
    blob = json.dumps(build_modules(args.root / "modules", check=True)).encode()
    ext_cli.fetch_catalog = partial(ext_cli.fetch_catalog, fetch=lambda url, limit: blob)
onboarding.running_wsl_distros = lambda: []
data = args.data_dir
workspace = data / "sample-project"
workspace.mkdir(parents=True, exist_ok=True)
local = create_local_node(data, adapters={})
local.app.setup_state = lambda: dict(diagnostics=[], custom_acp=[], adapter_paths={})
local.app.terminals.resolve = {"sample-project": workspace}.__getitem__

def shell(*args):
    backend = Mock()
    backend.read.side_effect = [b"Sample project ready\r\n", b""]
    backend.terminate.return_value = 0
    return backend

terminal._spawn = shell
demo = DemoNode(local.node_id, "Workstation", lambda event: hub._publish(event, demo=False))
scene = args.commander_hero or {}
if scene:
    from datetime import datetime, timedelta, timezone
    from hyperade_hub_gateway.demo import DemoAdapter

    approval = dict(method="item/commandExecution/requestApproval",
                    command=scene["command"], reason=scene["reason"])

    class HeroCodex(DemoAdapter):
        # Keep the real demo approval lifecycle, without preview deltas or artifacts.
        def _run(self, thread, active, prompt):
            with self.lock:
                if self.active.get(thread) is active:
                    active["approval"] = active["turn"]
                    self._emit(thread, "turn.approval_required", request_id=active["approval"], **approval)

        def get_thread(self, thread):
            detail = super().get_thread(thread)
            for pending in detail["pending_approvals"]:
                pending.update(approval)
            return detail

    local.name = local.app.name = scene["node"]
    codex = demo.adapters["codex"] = HeroCodex(local.node_id, "codex", demo.adapters["codex"].publish)
    codex.workspaces["sample-project"]["name"] = scene["workspace"]
    now = datetime.now(timezone.utc)
    # DemoAdapter lists threads in reverse insertion order.
    codex.threads = {
        key: dict(id=key, title=title, preview=preview, workspace_id="sample-project",
                  updated_at=(now - timedelta(minutes=minutes)).isoformat(), messages=[])
        for key, title, preview, minutes in reversed(scene["threads"])
    }
    codex.threads["release-notes"]["messages"] = [
        dict(role="user", text=scene["question"]), dict(role="assistant", text=scene["answer"])]

# Only this in-memory reviewer advertises hard read-only. Neither it nor the
# prompt-only control has an OS tool or a real workspace writer.
demo.adapters["agy-acp"].capabilities["read_only_enforced"] = True
for adapter in demo.adapters.values():
    adapter.workspaces["sample-project"]["path"] = str(workspace)
original_health = local.app.health
def health():
    result = original_health()
    result["capabilities"]["agents"] = True
    result["adapters"] = {key: dict(id=key, online=True, capabilities=a.capabilities)
                          for key, a in demo.adapters.items()}
    return result

def request(method, target, headers, body, **kwargs):
    path = target.partition("?")[0]
    if path.startswith(PREFIX + "/agents/") or path.startswith(PREFIX + "/artifacts/"):
        if method == "GET" and path.endswith("/checkpoints"):
            return reply([])
        return demo.request(method, target, headers, body)
    return local.app.request(method, target, headers, body, **kwargs)

local.app.health = health
local.request = request
with closing(Gateway(data_dir=data, web_dist=args.web_dist, local_node=local)) as hub:
    if not args.port:
        hub.theme_store.preferences({"locale": scene.get("lang", "en"), "start_tab": "topology"})
    with GatewayServer(("127.0.0.1", args.port), hub, isolated_token=args.isolated_token) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # This is our fresh isolated server, not a reused Hub. Keep the pinned peer proof.
            ticket = mint_loopback_ticket("127.0.0.1", server.server_port, server.token)
            print(json.dumps(dict(port=server.server_port, ticket=ticket)), flush=True)
            sys.stdin.buffer.read(1)
        finally:
            server.shutdown()
            thread.join()
`;

// Join a non-inheritable kill-on-close job before starting the Hub or spawning Chrome.
// Even a crashing browser parent cannot orphan renderer processes.
const WINDOWS_JOB = String.raw`
import ctypes as c, subprocess, sys
from ctypes import wintypes as w
k = c.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = w.HANDLE
job = w.HANDLE(k.CreateJobObjectW(None, None))
# JOBOBJECT_EXTENDED_LIMIT_INFORMATION, LimitFlags at offset 16.
info = c.create_string_buffer(144 if c.sizeof(w.HANDLE) == 8 else 112)
w.DWORD.from_buffer(info, 16).value = 0x2000
if not job or not k.SetInformationJobObject(job, 9, info, c.sizeof(info)):
    raise c.WinError(c.get_last_error())
if not k.AssignProcessToJobObject(job, w.HANDLE(-1)):
    raise c.WinError(c.get_last_error())
`;
const pythonFlags = ['-I', '-B', '-S', '-X', 'utf8', '-u', '-c'];

// Keep the original spelling (including '..') until the shared Python guard
// checks existing components, Windows aliases and the destination itself.
function output(dir, filename, input) {
  assert(dir, 'Empty output directory');
  const script = `
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from verify_release_bundle import builder, validate_output
path = validate_output(Path(sys.argv[2]) / sys.argv[3], [sys.argv[4]])
if sys.argv[5] == "write":
    builder._atomic_write(path, sys.stdin.buffer.read())
`;
  const result = spawnSync(args.python, [...pythonFlags, script, join(root, 'scripts/verify'),
    dir, filename, dist, input === undefined ? 'check' : 'write'], { input, windowsHide: true, timeout: 30000 });
  if (result.error) throw result.error;
  if (result.status !== 0) throw Error('Output rejected: ' + safe(result.stderr.toString().trim().split('\n').at(-1)));
}

async function environment(dir) {
  const keep = ['PATH', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'ProgramFiles', 'ProgramFiles(x86)',
    'DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'LANG'];
  const env = Object.fromEntries(keep.filter(k => process.env[k]).map(k => [k, process.env[k]]));
  for (const key of ['HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TMPDIR', 'TEMP', 'TMP',
    'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME']) env[key] = dir;
  if (win) {
    // Chrome can reject even an explicit --user-data-dir as the default profile
    // if LOCALAPPDATA is flattened into USERPROFILE. Keep both locations isolated.
    env.LOCALAPPDATA = join(dir, 'AppData', 'Local');
    env.APPDATA = join(dir, 'AppData', 'Roaming');
    for (const path of [env.LOCALAPPDATA, env.APPDATA]) await mkdir(path, { recursive: true });
  }
  return env;
}

function launch(ctx, kind, command, flags) {
  signal.throwIfAborted();
  if (win && kind === 'browser') {
    flags = [...pythonFlags, WINDOWS_JOB + 'sys.exit(subprocess.call(sys.argv[1:]))', command, ...flags];
    command = args.python;
  }
  const child = spawn(command, flags, {
    cwd: ctx.dir, env: ctx.env, detached: !win, windowsHide: true,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const proc = { child, kind, output: '', error: '' };
  child.stdout.setEncoding('utf8').on('data', v => { proc.output += v; });
  child.stderr.setEncoding('utf8').on('data', v => { proc.error = (proc.error + v).slice(-1500); });
  child.on('error', err => { proc.error = err.message; });
  proc.done = new Promise(done => child.once('close', code => { proc.closed = true; done(code); }));
  ctx.children.add(proc);
  return proc;
}

async function stop(ctx, proc) {
  const { child, kind } = proc;
  if (kind === 'hub' && !proc.closed) child.stdin.end();
  if (kind === 'hub' && !proc.closed) await Promise.race([proc.done, sleep(3000, null, { ref: false })]);
  if (child.pid && !win) {
    try { process.kill(-child.pid, 'SIGKILL'); }
    catch (e) { if (e.code !== 'ESRCH') throw e; }
  } else if (child.pid && !proc.closed) {
    child.kill('SIGKILL'); // Closing the Windows supervisor's handle kills the whole browser job.
  }
  const code = await Promise.race([proc.done, sleep(5000, 'timeout', { ref: false })]);
  assert.notEqual(code, 'timeout', kind + ' failed to exit');
  ctx.children.delete(proc);
  if (kind === 'hub') assert.equal(code, 0, 'Hub exit: ' + safe(proc.error));
}

async function until(ctx, label, probe, limit = timeout) {
  const end = Date.now() + limit;
  do {
    signal.throwIfAborted();
    for (const p of ctx.children) {
      if (p.closed) throw Error(p.kind + ' exited: ' + safe(p.error));
    }
    // A failed resource still fails the run, but does not invalidate later UI evidence.
    if (ctx.fatal) throw ctx.fatal;
    const result = await probe();
    if (ctx.fatal) throw ctx.fatal;
    if (result) return result;
    await sleep(75, undefined, { signal });
  } while (Date.now() < end);
  throw Error('Timeout: ' + label);
}

async function startHub(ctx, port = 0) {
  const script = win ? WINDOWS_JOB + HUB : HUB;
  ctx.hub = launch(ctx, 'hub', args.python, [...pythonFlags, script, root, '--data-dir', join(ctx.dir, 'data'),
    '--web-dist', dist, '--port', String(port), '--isolated-token', ...(ctx.name.startsWith('s5-') ? ['--catalog'] : []),
    ...(ctx.hero ? ['--commander-hero', JSON.stringify(ctx.hero)] : [])]);
  await until(ctx, 'waiting for Hub browser ticket', () => ctx.hub.output.includes('\n'));
  const ready = JSON.parse(ctx.hub.output);
  ctx.hub.output = '';
  assert(ready.port > 0 && (!port || port === ready.port) && /^[0-9a-f]{64}$/.test(ready.ticket), 'Bad Hub handshake');
  ctx.port = ready.port;
  ctx.origin = 'http://127.0.0.1:' + ctx.port;
  return ctx.origin + '/?ticket=' + ready.ticket;
}

async function startBrowser(ctx, browsers) {
  for (const [index, browser] of browsers.entries()) {
    const profile = join(ctx.dir, 'browser-' + index);
    const proc = launch(ctx, 'browser', browser, [...(args.headed ? [] : ['--headless=new']),
      ...(win && !args.headed && ctx.hero ? ['--window-position=-10000,-10000'] : []),
      '--user-data-dir=' + profile, '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1',
      '--no-first-run', '--no-default-browser-check', '--disable-extensions', '--disable-background-networking',
      '--disable-sync', '--disable-component-update', '--disable-breakpad', '--no-proxy-server',
      '--disable-default-apps', '--password-store=basic', '--lang=en-US', 'about:blank']);
    let port;
    try {
      const last = index + 1 === browsers.length;
      port = await until(ctx, 'DevToolsActivePort', async () => {
        try { return Number((await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]); }
        catch (e) { if (e.code !== 'ENOENT') throw e; }
      }, last ? timeout : Math.min(8000, timeout));
    } catch (error) {
      if (signal.aborted || index + 1 === browsers.length || (!proc.closed && error.message !== 'Timeout: DevToolsActivePort')) throw error;
      await stop(ctx, proc);
      const note = basename(browser) + ': ' + safe(error.message) + '; trying ' + basename(browsers[index + 1]);
      ctx.notes.push(note);
      console.warn('WARN ' + ctx.name + ' ' + note);
      continue;
    }
    ctx.browser = basename(browser);
    return discoverTab(ctx, port);
  }
}

async function discoverTab(ctx, port) {
  const endpoint = 'http://127.0.0.1:' + port;
  const target = await until(ctx, 'blank browser tab', async () => {
    const response = await fetch(endpoint + '/json/list', { signal: AbortSignal.any([signal, AbortSignal.timeout(timeout)]) });
    assert(response.ok, 'DevTools discovery failed');
    return (await response.json()).find(t => t.type === 'page' && t.url === 'about:blank');
  });
  assert(target.webSocketDebuggerUrl.startsWith('ws://127.0.0.1:' + port + '/devtools/page/'));
  return target.webSocketDebuggerUrl;
}

function fatal(ctx, reason) {
  const message = safe(reason);
  ctx.errors.push(message);
  ctx.fatal ??= Error(message);
}

function observe(ctx, method, p) {
  const { requestId: id, response, entry } = p;
  const fail = reason => ctx.errors.push(safe(reason));
  const path = url => url?.startsWith(ctx.origin + '/') ? new URL(url).pathname : '<other>';
  if (method === 'Page.frameNavigated' && !p.frame.parentId) ctx.documents++;
  if (method === 'Page.domContentEventFired') ctx.domReady = ctx.documents;
  if (method === 'Runtime.exceptionThrown') {
    fatal(ctx, 'Uncaught: ' + (p.exceptionDetails.exception?.description || p.exceptionDetails.text));
  }
  if (method === 'Runtime.consoleAPICalled' && p.type === 'error') {
    fail('console.error: ' + p.args.map(arg => arg.description || arg.value).join(' '));
  }
  if (method === 'Network.requestWillBeSent') {
    const route = path(p.request.url);
    const request = { id, method: p.request.method, route, action: ctx.action ?? ctx.name,
      http: /^https?:/.test(p.request.url),
      generation: ctx.documents + (p.type === 'Document' ? 1 : 0), order: ctx.requests.size,
      finished: false, canceled: false, logs: [] };
    ctx.requests.set(id, request);
    if (ctx.probe?.route === route && request.method === 'POST' && !ctx.probe.request) {
      request.probe = ctx.probe;
      ctx.probe.request = request;
    }
  }
  const request = ctx.requests.get(id ?? entry?.networkRequestId);
  if (method === 'Network.responseReceived') {
    const route = path(response.url);
    if (request) {
      request.status = response.status;
      request.sse = response.mimeType === 'text/event-stream' && response.status === 200;
      if (request.sse && route === '/api/events' && request.method === 'GET') request.stream = ++ctx.streams;
    }
    if (response.status >= 400) {
      if (response.status === 403 && request?.probe && route === request.route) request.blocked = true;
      else fail('HTTP ' + response.status + ' ' + route);
    }
  }
  if (method === 'Network.loadingFinished' && request) request.finished = true;
  if (method === 'Network.dataReceived' && request?.chunks && p.data) {
    request.chunks.push(Buffer.from(p.data, 'base64'));
  }
  if (method === 'Network.loadingFailed' || (method === 'Log.entryAdded' && entry.level === 'error')) {
    const route = request?.route ?? path(entry?.url);
    const message = p.errorText ?? entry.text;
    const diagnostic = method + ' ' + route + ': ' + message;
    const network = !entry || entry.source === 'network';
    if (!entry && request) {
      Object.assign(request, { finished: true, failure: message, canceled: p.canceled === true,
        failedAction: ctx.action ?? ctx.name });
    }
    if (network && ctx.name.startsWith('s6-') && ctx.down && request?.method === 'GET' &&
        ['/api/events', '/api/mesh/state'].includes(route) &&
        /net::ERR_(CONNECTION_(?:REFUSED|CLOSED|RESET|ABORTED)|EMPTY_RESPONSE|INCOMPLETE_CHUNKED_ENCODING|FAILED)\b/.test(message)) {
      ctx.expected.push(route + ': ' + safe(message));
      return;
    }
    // Log and Network events can arrive in either order. Pair by ID, never by time or URL alone.
    if (entry && network && request && (!entry.url || path(entry.url) === request.route) &&
        (/net::ERR_ABORTED\b/.test(message) || (request.probe && /\b403\b/.test(message)))) {
      request.logs.push({ diagnostic, aborted: /net::ERR_ABORTED\b/.test(message) });
    } else if (!entry && request?.canceled && message === 'net::ERR_ABORTED') {
      request.abort = diagnostic;
    } else fail(diagnostic);
  }
}

const sampleThread = '/api/nodes/local/agents/codex/threads/release-notes';

function lifecycle(c, r) {
  if (!r.canceled || r.failure !== 'net::ERR_ABORTED' || r.method !== 'GET') return;
  if (c.name === 's4-room-automations-reload' && r.stream && r.route === '/api/events') {
    if (r.action === 'enter-room' && r.failedAction === 'leave-room' && r === c.roomStream && r.unmounted) {
      return 'room unmount';
    }
    if (r.failedAction === 'reload' && r === c.reloadStream && c.freshStream?.generation === r.generation + 1 &&
        c.freshStream.stream > r.stream) return 'page reload';
  }
  if (!['s2-chat-diff-second-look', 's3-inbox-approvals', 'commander-hero'].includes(c.name) ||
      !['sample', 'send', 'open-review'].includes(r.action) || r.failedAction !== r.action ||
      r.route !== (r.action === 'open-review' ? c.reviewThread : sampleThread) + '/checkpoints') return;
  const replacement = [...c.requests.values()].find(next => next.order > r.order && next.generation === r.generation &&
    next.action === r.action && next.method === 'GET' && next.route === r.route && next.status === 200 &&
    next.finished && !next.failure);
  if (replacement) return 'TurnDiff replaced by HTTP 200 ' + replacement.id;
}

function finishNetwork(c) {
  for (const r of c.requests.values()) {
    const cause = r.abort && lifecycle(c, r);
    if (cause) c.expected.push(r.id + ' ' + r.route + ': canceled=true, ' + cause);
    else if (r.abort) c.errors.push(safe(r.abort + ' (canceled=true, no proven replacement or unmount)'));
    const verified = r.blocked && r.probe.verified;
    if (r.blocked && !verified) c.errors.push('HTTP 403 ' + r.route);
    for (const log of r.logs) {
      if (!(log.aborted ? cause : verified)) c.errors.push(safe(log.diagnostic));
    }
  }
}

// The Web UI reads a streaming fetch, not EventSource. Observe the actual page
// subscription without opening a second stream or injecting frontend events.
function currentStream(c) {
  return [...c.requests.values()].find(r => r.stream === c.streams && r.generation === c.documents && !r.finished);
}

async function watchStream(c) {
  const stream = currentStream(c);
  assert(stream, 'No live page SSE subscription');
  stream.chunks = [];
  const { bufferedData } = await c.call('Network.streamResourceContent', { requestId: stream.id });
  stream.chunks.unshift(Buffer.from(bufferedData, 'base64'));
  return stream;
}

function frames(stream, secret) {
  const raw = Buffer.concat(stream.chunks).toString('utf8');
  const events = raw.split(/\r?\n/).slice(0, -1).filter(line => line.startsWith('data:'))
    .map(line => JSON.parse(line.slice(5)));
  if (secret) assert(!raw.includes(secret) && !JSON.stringify(events).includes(secret), 'Sensitive sample in SSE');
  return events;
}

async function approvalEvent(c, stream, id, status, secret) {
  return until(c, 'live approval.external ' + status, () => {
    assert(currentStream(c) === stream, 'SSE subscription changed during approval');
    return frames(stream, secret).find(e => e.type === 'approval.external' && e.payload.id === id &&
      e.payload.status === status);
  });
}

async function connect(ctx, endpoint) {
  const socket = ctx.socket = new WebSocket(endpoint);
  const abort = () => socket.close();
  signal.addEventListener('abort', abort, { once: true });
  const pending = new Map();
  let seq = 0;
  socket.onmessage = event => {
    const { id, method, params, result, error } = JSON.parse(event.data);
    if (!id) return observe(ctx, method, params);
    const command = pending.get(id);
    if (!command) return;
    if (error) command.reject(Error(command.method + ': ' + error.message));
    else command.resolve(result);
  };
  socket.onclose = () => {
    signal.removeEventListener('abort', abort);
    for (const cmd of pending.values()) cmd.reject(Error('DevTools disconnected: ' + cmd.method));
    if (!ctx.closing) fatal(ctx, 'DevTools connection closed');
  };
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(Error('DevTools connection timed out')), timeout);
    socket.onopen = () => { clearTimeout(timer); resolve(); };
    socket.onerror = () => { clearTimeout(timer); reject(Error('DevTools connection failed')); };
  });
  const call = ctx.call = (method, params = {}) => {
    signal.throwIfAborted();
    const id = ++seq;
    let timer;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject, method });
      timer = setTimeout(() => reject(Error('CDP timeout: ' + method)), timeout);
      socket.send(JSON.stringify({ id, method, params }));
    }).finally(() => { clearTimeout(timer); pending.delete(id); });
  };
  for (const domain of ['Runtime', 'Log', 'Network', 'Page']) await call(domain + '.enable');
  await call('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
  await call('Emulation.setLocaleOverride', { locale: 'en-US' });
  ctx.eval = async (fn, ...args) => {
    const { result, exceptionDetails } = await call('Runtime.evaluate', {
      expression: '(' + fn + ')(...' + JSON.stringify(args) + ')', returnByValue: true, awaitPromise: true,
    });
    if (exceptionDetails) throw Error('Evaluation: ' + (exceptionDetails.exception?.description || exceptionDetails.text));
    return result.value;
  };
  ctx.wait = (fn, ...values) => until(ctx, fn.name + ' ' + values.join(' '), () => ctx.eval(fn, ...values));
  ctx.see = (selector, text = '') => ctx.wait(visible, selector, text);
  ctx.click = async (selector, text = '') => {
    const point = await ctx.wait(clickable, selector, text);
    for (const type of ['mouseMoved', 'mousePressed', 'mouseReleased']) {
      await call('Input.dispatchMouseEvent', { type, ...point, button: 'left', clickCount: 1 });
    }
  };
  ctx.fill = async (selector, text) => {
    await ctx.click(selector);
    assert(await ctx.eval(s => document.activeElement.matches(s) && document.activeElement.value === '', selector),
      'Expected empty focused control: ' + selector);
    await call('Input.insertText', { text });
    await ctx.wait(function entered(s, t) { return document.querySelector(s)?.value === t; }, selector, text);
  };
  ctx.select = async (selector, value) => {
    await ctx.wait(function choose(s, v) {
      const select = document.querySelector(s);
      if (!select || select.matches(':disabled') || ![...select.options].some(o => o.value === v && !o.disabled)) return false;
      select.value = v;
      select.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    }, selector, value);
    await ctx.wait(function selected(s, v) { return document.querySelector(s)?.value === v; }, selector, value);
  };
  ctx.api = async (route, body = null, status = 200) => {
    const res = await ctx.eval(async (url, payload) => {
      const response = await fetch(url, { redirect: 'error', cache: 'no-store', ...(payload === null ? {} : {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      }) });
      return { status: response.status, data: await response.json() };
    }, route, body);
    assert.equal(res.status, status, route + ': HTTP ' + res.status);
    return res.data;
  };
  ctx.shot = async (filename = ctx.name + '.png', dir = out) => {
    await ctx.eval(async () => {
      await document.fonts.ready;
      await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done())));
    });
    const { data } = await call('Page.captureScreenshot', { format: 'png', fromSurface: true });
    const png = Buffer.from(data, 'base64');
    assert.equal(png.readUInt32BE(0), 0x89504e47);
    assert.equal(png.readUInt32BE(16), ctx.width * ctx.scale, 'PNG width');
    assert.equal(png.readUInt32BE(20), ctx.height * ctx.scale, 'PNG height');
    output(dir, filename, png);
    ctx.screenshots.push(filename);
  };
}

function visible(selector, text) {
  return [...document.querySelectorAll(selector)].some(el =>
    el.checkVisibility({ opacityProperty: true, visibilityProperty: true }) && el.textContent.includes(text));
}

async function clickable(selector, text) {
  for (const el of document.querySelectorAll(selector)) {
    if (el.matches(':disabled') || !el.textContent.includes(text) ||
        !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
    el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    // Lazy panels and auto-scrolling chat feeds can move or replace the control after render.
    await new Promise(requestAnimationFrame);
    if (!el.isConnected || !el.matches(selector) || el.matches(':disabled') || !el.textContent.includes(text)) continue;
    const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (el.contains(document.elementFromPoint(x, y))) return { x, y };
  }
}

function gone(selector) { return !document.querySelector(selector); }

function newDocument(c, before) {
  return until(c, 'new main document ready', () => c.documents > before && c.domReady === c.documents);
}

// HTTP headers are not completion. Wait for a bounded quiet period with no
// outstanding HTTP transfers, except established event streams.
function settled(c) {
  let idleSince, count;
  return until(c, 'pending page requests', () => {
    if (count !== c.requests.size) {
      count = c.requests.size;
      idleSince = undefined;
    }
    if ([...c.requests.values()].some(r => r.http && !r.sse && !r.finished)) {
      idleSince = undefined;
      return false;
    }
    idleSince ??= Date.now();
    return Date.now() - idleSince >= 150;
  }, Math.min(timeout, 5000));
}

async function viewport(c, width, height, scale = 1, mobile = false) {
  Object.assign(c, { width, height, scale });
  await c.call('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: scale, mobile });
}

async function ready(c) {
  await c.see('.statusline', 'SSE');
  await c.see('.topology-page .view-deck');
  assert(c.streams, 'Expected authenticated SSE');
  const mesh = await c.api('/api/mesh/state');
  assert(mesh.local_setup && !mesh.demo_mode && mesh.nodes[0].adapters.some(a => a.id === 'codex'),
    'Expected an isolated local Codex agent');
}

async function chat(c) {
  c.action = 'sample';
  await c.click('nav button[aria-label="Commander"]');
  await c.see('nav button[aria-label="Commander"][aria-current=page]');
  await openSample(c);
  await c.see('.cmd-row[aria-current="true"]', 'Prepare release notes');
  await c.see('.cmd-chat-title', 'Codex');
  c.action = undefined;
}

async function openSample(c) {
  await c.see('.cmd-row', 'Prepare release notes');
  await settled(c);
  await c.click('.cmd-row', 'Prepare release notes');
  await c.see('.cmd-chat .cmd-turns [data-role="assistant"]', 'I drafted a checklist.');
  await settled(c);
}

async function send(c, text) {
  c.action = 'send';
  await c.fill('.cmd-chat .cmd-input-wrap textarea', text);
  await c.click('.cmd-chat .compose-actions button[type=submit]');
  await c.see('.cmd-turns [data-role="user"]', text);
}

async function assertSurfaceInvariants(c, label) {
  await settled(c);
  await c.eval(async function checkSurface(label) {
    await document.fonts.ready;
    const root = document.documentElement;
    const { scrollWidth, clientWidth } = root;
    if (label.startsWith('mobile-') && (innerWidth !== 390 || innerHeight !== 844))
      throw Error(label + ': expected 390x844, got ' + innerWidth + 'x' + innerHeight);
    if (scrollWidth > window.innerWidth + 1 || scrollWidth > clientWidth + 1)
      throw Error(label + ': html overflow: scrollWidth=' + scrollWidth +
        ', innerWidth=' + window.innerWidth + ', clientWidth=' + clientWidth);

    // Chromium serializes color-mix(in srgb, ...) as color(srgb ...), not rgb(...).
    // Normalize computed channels to [0, 1]; never treat an unknown color as transparent.
    function color(value, fail) {
      const match = /^(rgba?\(|color\(srgb\s+)([^)]+)\)$/.exec(value);
      if (!match) fail('unsupported color ' + value);
      const scale = match[1].startsWith('rgb') ? 255 : 1;
      const parts = match[2].trim().split(/[\s,/]+/).map((part, i) =>
        part.endsWith('%') ? parseFloat(part) / 100 : Number(part) / (i === 3 ? 1 : scale));
      if (parts.length === 3) parts.push(1);
      if (parts.length !== 4 || !parts.every(Number.isFinite)) fail('invalid color ' + value);
      return parts.map(v => Math.max(0, Math.min(1, v)));
    }

    // Paint back to front so the backdrop passed to over() is always opaque.
    function over(fg, bg) {
      return bg.map((v, i) => fg[i] * fg[3] + v * (1 - fg[3]));
    }

    function background(el, surface, fail) {
      const layers = [surface];
      for (let p = el.parentElement; p && layers.at(-1)[3] < 1; p = p.parentElement)
        layers.push(color(getComputedStyle(p).backgroundColor, fail));
      const base = root.dataset.theme === 'light' ? [1, 1, 1] : [0, 0, 0];
      return layers.reduceRight((bg, layer) => over(layer, bg), base);
    }

    function luminance(rgb) {
      const [r, g, b] = rgb.map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    }

    const actions = ':is(dialog[open], .panel, .notice, .onboarding-banner, .hub-connection, form.approval) button,' +
      ' .add-menu-wrap > button, button.approval-jump';
    let buttons = 0;
    for (const el of document.querySelectorAll('*')) {
      if (!el.offsetWidth || !el.offsetHeight || !el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
      const s = getComputedStyle(el);
      const fail = reason => {
        const selector = el.localName + (el.id ? '#' + el.id : '') + [...el.classList].map(k => '.' + k).join('');
        const text = el.innerText.trim().slice(0, 48) || el.getAttribute('aria-label');
        throw Error(label + ': ' + selector + ' ' + JSON.stringify(text) + ': ' + reason);
      };
      const top = parseFloat(s.borderTopWidth);
      const checkBorder = (side, width, ink) => {
        const px = parseFloat(width);
        if (px >= 3 && px > top && color(ink, fail)[3] > 0)
          fail(side + '=' + width + ' ' + ink + ', border-top=' + s.borderTopWidth);
      };
      checkBorder('border-left', s.borderLeftWidth, s.borderLeftColor);
      if (s.direction === 'ltr')
        checkBorder('border-inline-start', s.borderInlineStartWidth, s.borderInlineStartColor);

      if (!el.matches(actions) || el.matches('.theme-dot, .preset-card')) continue;
      buttons++;
      const surface = color(s.backgroundColor, fail);
      if (!surface[3] && !(top >= 1 && color(s.borderTopColor, fail)[3] > 0.2))
        fail('background=' + s.backgroundColor + ', border-top=' + s.borderTopWidth + ' ' + s.borderTopColor);
      const text = el.innerText.trim();
      if (/^[\u4e00-\u9fff]{2,4}$/.test(text) && el.clientHeight > el.clientWidth * 1.6)
        fail('squeezed CJK: ' + el.clientWidth + 'x' + el.clientHeight);
      if (!text || el.disabled) continue;
      const bg = background(el, surface, fail);
      const a = luminance(over(color(s.color, fail), bg)), b = luminance(bg);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      if (ratio < 3)
        fail('contrast=' + ratio.toFixed(3) + ', color=' + s.color + ', background=' + s.backgroundColor +
          ', effective rgb=' + bg.map(v => Math.round(v * 255)).join(','));
    }
    if (!buttons) throw Error(label + ': no visible action buttons matched ' + actions);
  }, label);
}

async function onboarding(c) {
  await c.see('html[lang="en"] dialog[open] .onboarding h3', 'Check local agents');
  await c.see('.onboarding-agents', 'Codex');
  await assertSurfaceInvariants(c, 'onboarding-en');
  await c.click('.onboarding button[aria-label="Switch to Chinese"]');
  await c.see('html[lang="zh-CN"] .onboarding h3', '确认本机 Agent');
  await c.see('dialog .dialog-heading', '欢迎使用 HyperADE');
  await assertSurfaceInvariants(c, 'onboarding-zh');
  await c.click('.onboarding button[aria-label="切换到英文"]');
  await c.see('html[lang="en"] .onboarding h3', 'Check local agents');
  for (const title of ['Add compute or pair computers', 'Desktop integration']) {
    await c.click('.onboarding footer button.primary', 'Next');
    await c.see('.onboarding h3', title);
  }
  await c.click('.onboarding footer button.primary', 'Finish');
  await c.wait(gone, '.onboarding');
  assert(await c.eval(() => localStorage.getItem('hyperade-onboarded-v1') === '1'));
  const choose = async preset => {
    await c.click('.theme-dot.' + preset);
    await c.see('html[data-theme=' + preset + '] .theme-dot.' + preset + '[aria-pressed=true]:enabled');
    await c.call('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 0, y: 0 });
  };
  for (const preset of ['dark', 'light', 'geek']) {
    await choose(preset);
    await c.see('.topology-page .view-deck');
    await assertSurfaceInvariants(c, 'topology-' + preset);
    await c.shot('s1-topology-' + preset + '.png');
  }
  await choose('dark');
  await viewport(c, 390, 844, 2, true);
  await c.see('.app.is-mobile .mobile-topology');
  await assertSurfaceInvariants(c, 'mobile-topology');
  await c.shot('s1-mobile-topology.png');
  await c.click('.mobile-tabs button.is-center-cmd');
  await c.see('.mobile-tabs button.is-center-cmd[aria-current=page]');
  await openSample(c);
  await c.click('.cmd-input-wrap textarea');
  assert(await c.eval(() => document.activeElement.matches('.cmd-input-wrap textarea')));
  await assertSurfaceInvariants(c, 'mobile-commander');
}

async function diff(c) {
  await chat(c);
  const { adapters } = (await c.api('/api/mesh/state')).nodes.find(node => node.id === 'local');
  assert(adapters.some(a => a.id === 'codex' && a.capabilities.read_only_enforced !== true) &&
    adapters.some(a => a.id === 'agy-acp' && a.capabilities.read_only_enforced === true), 'Missing capability contrast');
  const stream = await watchStream(c);
  const turns = () => frames(stream).filter(e => e.type === 'turn.started');
  await send(c, 'Review the release checklist.');
  await c.see('.cmd-turns [data-role="assistant"]', 'Demo preview is ready.');
  await settled(c);
  c.action = undefined;
  await c.click('.conversation-header button.war-mini-btn[aria-pressed]', 'Git changes');
  await c.see('dialog[open] .diff-file', 'app.py');
  await c.see('dialog .diff-cell[data-kind=delete] code', "status = 'draft'");
  await c.see('dialog .diff-cell[data-kind=add] code', "status = 'ready'");
  await c.shot();
  await c.click('dialog[open]:has(.diff-review) .dialog-heading button');
  await c.wait(gone, '.diff-review');
  await c.see('.cmd-turns [data-role="assistant"]:has(.war-mini-btn)', 'Demo preview is ready.');
  const open = () => c.click('.cmd-turns [data-role="assistant"] .war-mini-btn', 'Second Look');
  const form = 'dialog[open] .cmd-handoff-form ';
  const target = form + 'select:has(option[value="agy-acp"])';
  const focus = 'Review the status transition';
  const requests = () => [...c.requests.values()].filter(r => r.method === 'POST' &&
    (r.route.endsWith('/second-look') || r.route.endsWith('/turns')));
  await until(c, 'source turn on SSE', () => turns().length === 1);
  const before = requests().length;
  await open();
  await c.see('dialog[open] .dialog-heading', 'Second Look review');
  await c.select(target, 'codex');
  await c.see(form + '.cmd-warn-banner strong', 'Prompt-only read-only');
  await c.see(form + '.cmd-warn-banner', 'target may still modify files');
  await c.select(target, 'agy-acp');
  await c.see(form + '.badge', 'Hard read-only enforced');
  await c.wait(gone, form + '.cmd-warn-banner');
  await c.fill(form + 'textarea[maxlength="1000"]', focus);
  await c.click('dialog .cmd-handoff-flags input:checked');
  await c.see('dialog .cmd-handoff-flags input:not(:checked)');
  await c.click('dialog[open]:has(.cmd-handoff-form) .dialog-heading button');
  await c.wait(gone, 'dialog[open]');
  await c.see('.cmd-chat .cmd-input-wrap textarea');
  await settled(c);
  assert.equal(requests().length, before, 'Closing Second Look dispatched a write');
  assert.equal(turns().length, 1, 'Closing Second Look started a turn');
  await open();
  await c.select(target, 'agy-acp');
  await c.see(form + '.badge', 'Hard read-only enforced');
  await c.fill(form + 'textarea[maxlength="1000"]', focus);
  await c.click(form + '.cmd-handoff-flags input:checked');
  await c.see(form + '.cmd-handoff-flags input:not(:checked)');
  await c.click(form + 'button[type=submit]');
  await c.see('dialog .cmd-handoff-preview strong', 'Antigravity');
  await c.see('dialog .cmd-handoff-preview .badge:not(.warning)', 'Hard read-only enforced');
  const id = await c.eval(() => document.querySelector('dialog .cmd-handoff-ref code').textContent);
  assert.match(id, /^[a-f0-9]{20}$/);
  c.reviewThread = '/api/nodes/local/agents/agy-acp/threads/' + id;
  await until(c, 'completed review turn', () => frames(stream).some(e => e.type === 'turn.completed' &&
    e.thread_id === id && e.adapter_id === 'agy-acp'));
  assert(currentStream(c) === stream && turns().length === 2 && turns()[1].thread_id === id);
  assert.deepEqual(requests().slice(before).map(r => [r.route, r.status]), [[sampleThread + '/second-look', 201]]);
  const detail = await c.api(c.reviewThread);
  assert.equal(detail.messages.length, 2);
  assert(detail.messages[0].text.includes(focus) && detail.messages[0].text.includes('Demo preview is ready.') &&
    detail.messages[0].text.includes('Hard read-only mode is enforced by your adapter.'));
  assert(detail.messages[1].role === 'assistant' && detail.messages[1].text.startsWith('Demo preview is ready. Model: '));
  c.action = 'open-review';
  await c.click('dialog[open] button.primary', 'Open thread');
  await c.wait(gone, 'dialog[open]');
  await c.see('.cmd-chat-title', 'Antigravity');
  await c.see('.cmd-turns [data-role="user"]', focus);
  await c.see('.cmd-turns [data-role="assistant"]', detail.messages[1].text);
  await c.shot(c.name + '-review.png');
}

async function blockedApproval(c, route, decision) {
  const probe = c.probe = { route };
  try {
    const denied = await c.api(route, { decision }, 403);
    assert.equal(denied.error, 'filtered_decision_blocked');
    await until(c, 'filtered approval 403 observed by CDP', () => probe.request?.blocked);
    probe.verified = true;
    c.expected.push('403 ' + route);
  } finally {
    c.probe = null;
  }
}

async function approvals(c) {
  const external = '/api/approvals/external';
  await settled(c);
  const stream = await watchStream(c);
  const normal = await c.api(external, {
    title: 'Check release notes', summary: 'Review the staged changes once.', risk_level: 'low',
  }, 201);
  await c.see('button.shell-inbox .inbox-badge', '1');
  await c.click('button.shell-inbox');
  const ordinary = 'dialog[open] .inbox-card:not(.inbox-card-filtered)';
  await c.see(ordinary + ' strong', normal.title);
  await c.see(ordinary + ' .inbox-actions button.primary:enabled', 'Accept');
  await assertSurfaceInvariants(c, 'inbox-ordinary');
  await c.click(ordinary + ' .inbox-actions button.primary', 'Accept');
  await c.wait(gone, '.inbox-card');
  await c.see('dialog[open] .notice', 'Nothing waiting for your decision.');
  assert.equal((await c.api(external + '/' + normal.id)).status, 'approved');
  const sample = 'sk-live-' + 'testonly'.repeat(3);
  c.redaction = { stream, sample };
  const filtered = await c.api(external, { title: 'Check input', summary: 'Use ' + sample, risk_level: 'high' }, 201);
  const inbox = await c.api('/api/inbox?status=pending');
  const item = inbox.items.find(row => row.request_id === filtered.id);
  assert(filtered.filtered && item?.filtered && !JSON.stringify([filtered, inbox]).includes(sample), 'Expected redaction');
  const event = await approvalEvent(c, stream, filtered.id, 'pending', sample);
  assert(event.payload.filtered && event.payload.summary === filtered.summary, 'Unfiltered approval SSE');
  await c.see('dialog[open] .inbox-card-filtered strong', filtered.title);
  const actions = 'dialog[open] .inbox-card-filtered .inbox-actions button';
  await c.see(actions + '.primary:disabled', 'Accept');
  await c.see(actions + ':enabled', 'Decline');
  assert(!await c.eval(t => document.body.innerText.includes(t), sample), 'Unredacted sensitive sample');
  await assertSurfaceInvariants(c, 'inbox-filtered');
  assert.match(filtered.id, /^ext-[a-f0-9]{24}$/);
  const url = external + '/' + filtered.id;
  for (const [route, decision] of [['/api/inbox/' + item.id + '/resolve', 'accept'], [url + '/respond', 'approve']]) {
    await blockedApproval(c, route, decision);
    const saved = await c.api(url);
    const pending = await c.api('/api/inbox?status=pending');
    assert(saved.status === 'pending' && saved.filtered && !JSON.stringify([saved, pending]).includes(sample));
    assert(pending.items.some(row => row.id === item.id && row.request_id === filtered.id && row.filtered));
  }
  await c.shot();
  await c.click(actions, 'Decline');
  await c.wait(gone, '.inbox-card');
  await c.see('dialog[open] .notice', 'Nothing waiting for your decision.');
  assert.equal((await c.api(external + '/' + filtered.id)).status, 'denied');
  await approvalEvent(c, stream, filtered.id, 'denied', sample);
  assert.equal((await c.api('/api/inbox')).pending_count, 0);

  await settled(c);
  await c.click('dialog[open] .dialog-heading button');
  await c.wait(gone, 'dialog[open]');
  await chat(c);
  await send(c, 'Please approve release verification.');
  const card = '.cmd-turns form.approval';
  await c.see(card + ' button.primary:enabled', 'Approve once');
  await c.see(card + ' button:not(.primary):enabled', 'Decline');
  await assertSurfaceInvariants(c, 'commander-approval');
  await c.shot('s3-commander-approval.png');
  c.action = undefined;
  await c.click(card + ' button', 'Decline');
  await c.wait(gone, card);
  await c.see('.cmd-turns [data-role="assistant"]', 'Simulated action declined.');
  assert.deepEqual((await c.api(sampleThread)).pending_approvals, []);
  assert.equal((await c.api('/api/inbox')).pending_count, 0);
}

async function persistence(c) {
  const title = 'Release review', name = 'Review reminders';
  const form = 'dialog[open] form.room-ui ';
  const create = form + '.primary[type=submit]';
  await c.click('nav button[aria-label="Rooms"]');
  await c.see('.room-layout .room-list');
  await c.click('.room-layout aside > button.primary');
  await c.fill(form + 'input[required][maxlength="200"]', title);
  await c.click(form + 'button', 'Add seat');
  const seat = form + '.room-tile select:has(option[value=';
  for (const value of ['local', 'codex', 'sample-project']) await c.select(seat + value + '])', value);
  const shellStream = currentStream(c);
  assert(shellStream, 'Missing shell SSE before room creation');
  c.action = 'enter-room';
  await c.click(create);
  await c.see('.room-layout header h2', title);
  c.roomStream = await until(c, 'additional room SSE subscription', () => {
    const stream = currentStream(c);
    return stream?.action === 'enter-room' && stream !== shellStream && !shellStream.finished && stream;
  });
  const [room] = (await c.api('/api/rooms?status=active')).rooms;
  assert.equal(room.title, title);
  await settled(c);
  c.action = 'leave-room';
  await c.click('nav button[aria-label="Automations"]');
  await c.see('.room-ui .notice', 'No rules yet.');
  await c.wait(gone, '.room-layout');
  await until(c, 'room stream stopped on unmount', () => c.roomStream.finished);
  assert(!shellStream.finished, 'Room unmount closed shell SSE');
  c.roomStream.unmounted = true;
  c.action = undefined;
  await c.click('.room-ui header button.primary', 'Create rule');
  await c.fill(form + 'input[required]:not([type=number])', name);
  await c.select(form + 'select:has(option[value=room])', 'room');
  await c.fill(form + 'textarea[required][placeholder*="room_id"]', JSON.stringify({ room_id: room.id }));
  await c.fill(form + 'textarea[required]:not([placeholder])', 'Summarize the open review tasks.');
  await c.click(create);
  const toggle = '.room-ui article input[role=switch]';
  await c.see('.room-ui article h2', name);
  await settled(c);
  await c.click(toggle + ':not(:checked)');
  await c.see(toggle + ':checked:enabled');
  const rule = async () => {
    const { automations } = await c.api('/api/automations');
    assert.equal(automations.length, 1);
    const [item] = automations;
    assert(item.enabled && item.name === name && item.target.room_id === room.id);
    return item.id;
  };
  const id = await rule();
  await settled(c);
  const before = c.documents, streams = c.streams;
  c.reloadStream = shellStream;
  assert(!shellStream.finished, 'Missing shell SSE before reload');
  c.action = 'reload';
  await c.call('Page.reload', { ignoreCache: true });
  await newDocument(c, before);
  c.freshStream = await until(c, 'fresh SSE in reloaded document', () => c.streams > streams && currentStream(c));
  assert.equal(c.freshStream.generation, before + 1);
  await c.see('.room-ui article h2', name);
  assert(await c.eval(() => performance.getEntriesByType('navigation')[0].type === 'reload'));
  await c.see(toggle + ':checked:enabled');
  assert.equal(await rule(), id);
  c.action = undefined;
  await c.click('nav button[aria-label="Rooms"]');
  await c.see('.room-choice[aria-current=true]', title);
  await c.see('.room-layout header h2', title);
  const restored = await c.api('/api/rooms/' + room.id);
  assert.equal(restored.room.title, title);
  assert(restored.seats.some(s => s.adapter_id === 'codex' && s.workspace_id === 'sample-project'));
  await c.shot();
}

async function surfaces(c) {
  await chat(c);
  await c.click('.conversation-header button[title="Embedded terminal"]');
  await c.see('dialog.terminal-drawer[open] .terminal-screen', 'Sample project ready');
  await c.see('.terminal-drawer header [role=status]', 'Exited · code 0');
  await cleanSurface(c);
  await c.shot(c.name + '-terminal.png');
  await c.click('.terminal-drawer header button:last-child');
  await c.wait(gone, '.terminal-drawer');
  await settled(c);
  await c.click('nav button[aria-label="File Drop"]');
  await c.see('.freight .log-empty', 'No matching records');
  await c.see('.freight', 'DROP V2');
  await cleanSurface(c);
  await c.shot(c.name + '-drop.png');
  await settled(c);
  // Use App's direct route, not General (which requests optional Web Push crypto).
  await c.eval(() => { location.hash = '#settings/extensions'; });
  await c.see('.settings-sidebar a[href="#settings/extensions"][aria-current=page]');
  await c.see('.ext-hub [role=tab][aria-selected=true]', 'Installed');
  await c.see('.ext-hub [id$="-panel-installed"]', 'No external extensions loaded');
  await cleanSurface(c);
  await c.click('.ext-hub [role=tab][aria-controls$="-panel-catalog"]', 'Catalog');
  await c.see('.ext-hub [role=tab][aria-selected=true]', 'Catalog');
  await c.wait(function catalog() {
    return document.querySelectorAll('.ext-hub [id$="-panel-catalog"] .ext-grid .ext-card').length === 11;
  });
  assert(![...c.requests.values()].some(r => r.route === '/api/notify/webpush/key'), 'Unexpected General settings mount');
  await c.shot();
}

async function cleanSurface(c) {
  const selector = '.notice.danger,.cmd-live-err,.cmd-alert [role=alert],.terminal-notice';
  assert(await c.eval(gone, selector), 'Unexpected frontend error notice');
}

async function recovery(c) {
  await settled(c);
  const { port, streams, documents } = c;
  c.down = true;
  await stop(c, c.hub);
  await c.wait(gone, '.statusline');
  await c.see('#main .notice.danger', 'Lost connection to the local Hub.');
  await c.see('.page-foot', 'OFFLINE');
  await c.shot(c.name + '-offline.png');
  // BrowserSessions are process-local. Renew the cookie with a fresh one-use
  // ticket before any retry can hit the new process with a stale session.
  // No UI state writes, event injection, manual reconnect or document reload.
  await c.call('Fetch.enable', { patterns: [{ urlPattern: c.origin + '/api/mesh/state*' }] });
  const ticket = await startHub(c, port);
  assert(await c.eval(async url => {
    const r = await fetch(url, { cache: 'no-store', credentials: 'same-origin' });
    return r.ok && r.redirected && r.url === location.origin + '/';
  }, ticket), 'Session renewal failed');
  c.down = false;
  await c.call('Fetch.disable');
  await until(c, 'automatic fresh SSE subscription', () => c.streams > streams && currentStream(c));
  await ready(c);
  assert.equal(c.documents, documents, 'UI reloaded instead of recovering');
  await c.wait(gone, '#main .notice.danger');
  await settled(c);
  const stream = await watchStream(c);
  await c.wait(gone, 'button.shell-inbox .inbox-badge');
  const title = 'Recovered approval ' + Date.now();
  const item = await c.api('/api/approvals/external', {
    title, summary: 'Check delivery after restart.', risk_level: 'low',
  }, 201);
  await approvalEvent(c, stream, item.id, 'pending');
  await until(c, 'live inbox.updated after restart', () => frames(stream).some(e =>
    e.type === 'inbox.updated' && e.payload.pending_count === 1));
  await c.see('button.shell-inbox .inbox-badge', '1');
  await c.click('button.shell-inbox');
  await c.see('dialog[open] .inbox-card strong', title);
  assert.equal(c.documents, documents, 'Document changed during recovered delivery');
  assert(currentStream(c) === stream, 'Recovered subscription interrupted');
  await c.shot();
}

// Each locale gets a fresh Hub and browser profile, including its own pending decision.
const commanderScenes = {
  'commander-hero': {
    lang: 'en', node: 'Workstation', workspace: 'hyperade-demo',
    threads: [
      ['release-notes', 'Verify the v1.0.0 release checklist', 'Run the full test suite', 0],
      ['bundle', 'Audit the bundle size budget', 'Compare compressed sizes', 14],
      ['inbox', 'Review the approval inbox', 'Check keyboard navigation', 48],
      ['reconnect', 'Test offline recovery', 'Resume a conversation after reconnecting', 180],
      ['docs', 'Update the quickstart guide', 'Walk through the first session', 1440],
    ],
    question: 'What’s left before we can tag v1.0.0? Check the versions, bundle size, and tests.',
    answer: '**One check left** before we tag `v1.0.0`.\n' +
      '| Check | Status | Details |\n| --- | --- | --- |\n' +
      '| Versions | Passed | The Hub, Node Agent, and desktop shell all report 1.0.0. |\n' +
      '| Web bundle | Passed | The initial JS and CSS fit the 60 KiB gzip budget. |\n' +
      '| Regression tests | Pending | The full suite hasn’t run on this revision yet. |',
    followUp: 'Run the tests locally and summarize any failures. Don’t create a tag yet.',
    reason: 'Allow Codex to run the full test suite in hyperade-demo?',
  },
  'commander-hero.zh-CN': {
    lang: 'zh-CN', node: '本机', workspace: '示例项目',
    threads: [
      ['release-notes', '核查 v1.0.0 发版清单', '运行全量测试', 0],
      ['bundle', '优化首屏打包体积', '对比压缩前后的大小', 14],
      ['inbox', '检查审批收件箱', '确认能否用键盘完成审批', 48],
      ['reconnect', '测试断线重连', '重连后继续上次的对话', 180],
      ['docs', '更新快速入门指南', '补充首次对话的操作步骤', 1440],
    ],
    question: '打 v1.0.0 标签前还差哪些检查？帮我核对一下版本号、首屏包体积和测试结果。',
    answer: '打 `v1.0.0` 标签前，**只剩一项检查**。\n' +
      '| 检查项 | 状态 | 核查结果 |\n| --- | --- | --- |\n' +
      '| 版本号 | 通过 | 网关、节点服务和桌面端的版本号均为 1.0.0。 |\n' +
      '| 首屏资源 | 通过 | 首屏脚本和样式压缩后合计不到 60 KiB。 |\n' +
      '| 回归测试 | 待运行 | 当前提交还没有跑过全量测试。 |',
    followUp: '在本机跑一遍全量测试，列出失败的用例。先别打标签。',
    reason: '允许 Codex 在示例项目中运行全量测试吗？',
  },
};

async function checkHeroFrame() {
  await document.fonts.ready;
  const nav = document.querySelector('.top nav');
  const feed = document.querySelector('.cmd-turns');
  const card = feed.querySelector('form.approval');
  for (const el of [document.documentElement, nav, feed, card, card.querySelector('pre')]) {
    if (el.scrollWidth > el.clientWidth) throw Error(el.tagName + ' overflows: ' + el.scrollWidth + '/' + el.clientWidth);
  }
  const bounds = feed.getBoundingClientRect();
  if (bounds.top < 0 || bounds.bottom > innerHeight || feed.scrollHeight > feed.clientHeight)
    throw Error('Conversation clipped: ' + feed.scrollHeight + '/' + feed.clientHeight);
  if (feed.querySelector('.artifact-image, .reply-asset-card, iframe')) throw Error('Unexpected demo preview');
  for (const button of document.querySelectorAll('.top nav button, .cmd-turns .war-mini-btn, form.approval button')) {
    const r = button.getBoundingClientRect();
    if (button.disabled || r.left < 0 || r.right > innerWidth || r.top < 0 || r.bottom > innerHeight ||
        !button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)))
      throw Error('Unreachable: ' + button.textContent);
  }
}

async function commanderHero(c) {
  const { lang, threads, workspace, question, followUp, reason, command } = c.hero;
  const [thread, title] = threads[0];
  const en = lang === 'en';
  await c.click('html[lang="' + lang + '"] nav button', en ? 'Commander' : '总指挥');
  await c.see('.cmd-row', title);
  // Start the pending turn before opening the feed so TurnDiff reads one stable snapshot.
  await c.api('/api/nodes/local/agents/codex/turns', { thread_id: thread, prompt: followUp });
  await c.see('.top nav .nav-count', '1');
  await settled(c);
  await c.click('.cmd-row', title);
  await c.see('.cmd-chat-title', workspace);
  await c.see('.cmd-turns [data-role="user"]', question);
  await c.see('.cmd-turns [data-role="user"]', followUp);
  await c.see('.cmd-turns .reply-table', en ? 'Regression tests' : '回归测试');
  await c.see('.cmd-turns form.approval code', command);
  await c.see('.cmd-turns form.approval p', reason);
  await c.see('.cmd-turns form.approval button.primary:enabled', en ? 'Approve once' : '仅批准本次');
  await c.see('.cmd-turns form.approval button:not(.primary):enabled', en ? 'Decline' : '拒绝');
  await c.see('.cmd-turns [data-role="assistant"] .war-mini-btn', en ? 'Second Look' : '请其他 Agent 复核');
  await settled(c);
  for (const preset of ['light', 'dark']) {
    await c.click('.theme-dot.' + preset);
    await c.see('html[data-theme=' + preset + '] .theme-dot.' + preset + '[aria-pressed=true]:enabled');
    await c.call('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 0, y: 0 });
    await settled(c);
    await c.eval(checkHeroFrame);
    await c.shot('hero-commander-' + preset + (en ? '' : '.zh-CN') + '.png', hero);
  }
}

const scenarios = {
  's1-onboarding-i18n-mobile': onboarding,
  's2-chat-diff-second-look': diff,
  's3-inbox-approvals': approvals,
  's4-room-automations-reload': persistence,
  's5-terminal-drop-extensions': surfaces,
  's6-disconnect-recovery': recovery,
};

async function run(name, test, browser) {
  const started = Date.now();
  const c = { name, children: new Set(), requests: new Map(), documents: 0, streams: 0,
    screenshots: [], notes: [], errors: [], expected: [] };
  if (test === commanderHero) c.hero = { ...commanderScenes[name], command: 'python -B -S -X utf8 scripts/run_all_tests.py' };
  let bodyCompleted = false;
  const record = err => {
    const message = safe(err.message);
    if (!c.errors.includes(message)) c.errors.push(message);
  };
  try {
    c.dir = await mkdtemp(join(await realpath(tmpdir()), 'hyperade-e2e-'));
    c.env = await environment(c.dir);
    await connect(c, await startBrowser(c, browser));
    if (c.hero) await viewport(c, 1600, 900, 2);
    else await viewport(c, test === diff ? 1152 : 1440, 900);
    const url = await startHub(c);
    const before = c.documents;
    const navigation = await c.call('Page.navigate', { url });
    assert(!navigation.errorText, navigation.errorText);
    await newDocument(c, before);
    await c.see('dialog[open] .onboarding');
    assert(await c.eval(() => !location.search), 'One-use ticket still in URL');
    await ready(c);
    if (test !== onboarding) {
      await c.click('.onboarding footer > button');
      await c.wait(gone, '.onboarding');
    }
    await test(c);
    bodyCompleted = true;
    await cleanSurface(c);
    assert(c.screenshots.length, 'Missing screenshot');
  } catch (err) {
    record(err);
    if (c.shot && !signal.aborted && c.socket.readyState === WebSocket.OPEN) {
      try { await c.shot(name + '-failure.png'); }
      catch (captureError) { record(captureError); }
    }
  } finally {
    if (c.call && !signal.aborted && !c.fatal && c.socket.readyState === WebSocket.OPEN) {
      try { await settled(c); }
      catch (err) { record(err); }
    }
    c.closing = true;
    try { c.socket?.close(); }
    catch (err) { record(err); }
    for (const proc of c.children) {
      try { await stop(c, proc); }
      catch (err) { record(err); }
    }
    if (c.dir) {
      try { await rm(c.dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 150 }); }
      catch (err) { record(err); }
    }
  }
  finishNetwork(c);
  if (c.redaction) {
    try { frames(c.redaction.stream, c.redaction.sample); }
    catch (err) { record(err); }
  }
  const networkFailures = [...c.requests.values()].filter(r => r.failure).map(r => ({
    requestId: r.id, method: r.method, route: r.route, generation: r.generation, action: r.action,
    failedAction: r.failedAction, errorText: r.failure, canceled: r.canceled,
  }));
  const status = c.errors.length ? 'FAIL' : 'PASS';
  const ms = Date.now() - started;
  console.log(status + ' ' + name + ' (' + ms + ' ms)' + (c.errors.length ? ': ' + c.errors.join('; ') : ''));
  return { name, status, bodyCompleted, ms, browser: c.browser, screenshots: c.screenshots, networkFailures,
    expected: c.expected, notes: c.notes, errors: c.errors };
}

async function main() {
  if (args.help) {
    console.log('node scripts/verify/e2e_cdp.mjs [--web-dist dir] [--python exe] [--out-dir dir] [--only s1,s2] ' +
      '[--concurrency n] [--timeout ms] [--headed] [--capture-commander-hero dir]\n' + Object.keys(scenarios).join('\n'));
    return;
  }
  const report = { results: [], status: 'FAIL' };
  output(out, 'report.json');
  if (hero !== undefined) output(hero, 'hero-commander-light.png');
  try {
    assert(Number(process.versions.node.split('.')[0]) >= 22 && typeof WebSocket === 'function', 'Node 22+ required');
    assert(Number.isInteger(concurrency) && concurrency > 0 && concurrency <= 15, 'Concurrency must be 1..15');
    assert(Number.isInteger(timeout) && timeout > 0 && timeout < 2 ** 31, 'Invalid timeout');
    assert(!hero || args.only === undefined, 'Hero mode cannot be combined with --only');
    const all = Object.keys(scenarios);
    const selected = args.only === undefined ? all : [...new Set(args.only.split(',').map(value => {
      const id = value.trim();
      const name = all.find(key => key === id || key.split('-')[0] === id);
      assert(name, 'Unknown scenario: ' + id);
      return name;
    }))];
    assert(existsSync(join(dist, 'index.html')), 'Missing built Web UI: supply --web-dist (no automatic install)');
    const browser = findBrowsers();
    const queue = hero ? Object.keys(commanderScenes).map(key => [key, commanderHero])
      : selected.map(key => [key, scenarios[key]]);
    async function worker() {
      while (queue.length && !signal.aborted) {
        const [name, test] = queue.shift();
        report.results.push(await run(name, test, browser));
      }
    }
    await Promise.all(Array.from({ length: Math.min(queue.length, concurrency) }, worker));
    signal.throwIfAborted();
    report.results.sort((a, b) => a.name.localeCompare(b.name));
    if (report.results.every(row => row.status === 'PASS')) report.status = 'PASS';
  } catch (err) {
    report.error = safe(err.message);
    console.error(report.error);
  }
  output(out, 'report.json', JSON.stringify(report, null, 2) + '\n');
  const passed = report.results.filter(r => r.status === 'PASS').length;
  console.log(report.status + ': ' + passed + '/' + report.results.length + ' passed');
  if (report.status !== 'PASS') process.exitCode ||= 1;
}

for (const [name, code] of [['SIGINT', 130], ['SIGTERM', 143]]) {
  process.on(name, () => {
    process.exitCode = code;
    cancelled.abort(Error('Interrupted: ' + name));
  });
}
await main();
