import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import ts from 'typescript';

// Load the browser modules as ES modules without a dev server or emitted files.
async function moduleUrl(name, imports = {}) {
  const source = await readFile(new URL(`../src/${name}.ts`, import.meta.url), 'utf8');
  let { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext } });
  for (const [from, to] of Object.entries(imports)) outputText = outputText.replace(`from '${from}'`, `from ${JSON.stringify(to)}`);
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`;
}

const apiUrl = await moduleUrl('api');
const { watchEvents } = await import(apiUrl);
const settle = async () => { await setImmediate(); await setImmediate(); };
const event = (seq, type, payload = {}) => ({ seq, type, payload, node_id: 'local', adapter_id: 'codex', thread_id: 'thread' });
const frame = (seq, type, payload) => `data: ${JSON.stringify(event(seq, type, payload))}\n\n`;

function stream(signal) {
  const { readable, writable } = new TransformStream();
  const writer = writable.getWriter();
  signal.addEventListener('abort', () => { void writer.abort().catch(() => {}); }, { once: true });
  return {
    response: new Response(readable, { headers: { 'Content-Type': 'text/event-stream' } }),
    send: text => writer.write(new TextEncoder().encode(text)),
    end: () => writer.close(),
  };
}

test('SSE heartbeat formats extend idle time without moving the cursor; timeout drops the cursor', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const urls = [], live = [], events = [], recovery = [];
  let link;
  t.mock.method(globalThis, 'fetch', (url, { signal }) => {
    urls.push(url);
    return Promise.resolve((link = stream(signal)).response);
  });
  const close = watchEvents(row => events.push(row.seq), connected => live.push(connected), async () => { recovery.push('snapshot'); });
  t.after(close);
  await settle();
  assert.deepEqual(urls, ['/api/events']);
  for (const heartbeat of [': heart', 'event: heartbeat\r\n\r\n', frame(999, 'heartbeat')]) {
    t.mock.timers.tick(40_000);
    await link.send(heartbeat);
    if (heartbeat === ': heart') await link.send('beat\n\n');
    await settle();
    assert.deepEqual(live, [true]);
  }
  await link.send(frame(1, 'turn.delta', { delta: 'a' }));
  await settle();
  assert.deepEqual(events, [1]);
  t.mock.timers.tick(45_000);
  await settle();
  assert.deepEqual(live, [true, false]);
  t.mock.timers.tick(500);
  await settle();
  assert.deepEqual(recovery, ['snapshot']);
  assert.deepEqual(urls, ['/api/events', '/api/events']);
});

test('a rejected positive cursor performs recovery before opening a cursor-free connection', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    calls.push(url);
    return calls.length === 1 ? new Response(null, { status: 409 }) : stream(signal).response;
  });
  const close = watchEvents(() => {}, () => {}, async () => { calls.push('snapshot'); }, 900);
  t.after(close);
  await settle();
  t.mock.timers.tick(500);
  await settle();
  assert.deepEqual(calls, ['/api/events?since=900', 'snapshot', '/api/events']);
});

test('tokens share one frame update, flush before approvals, and reconnect refreshes mesh and detail', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const frames = new Map();
  let id = 0;
  Object.assign(globalThis, {
    location: { hash: '', origin: 'http://example.test' },
    requestAnimationFrame: fn => (frames.set(++id, fn), id),
    cancelAnimationFrame: key => frames.delete(key),
  });
  t.after(() => {
    for (const name of ['location', 'requestAnimationFrame', 'cancelAnimationFrame']) delete globalThis[name];
  });
  const state = await import(await moduleUrl('state', { './api': apiUrl, 'preact/compat': import.meta.resolve('preact/compat') }));
  const target = { node: 'local', adapter: 'codex' };
  const key = state.threadKey(target, 'thread');
  const calls = [];
  let demo = false;
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal, body } = {}) => {
    calls.push(url);
    if (url === '/api/events') return (link = stream(signal)).response;
    if (url === '/api/demo/toggle') {
      demo = JSON.parse(body).enabled;
      return Response.json({ enabled: demo });
    }
    if (url === '/api/mesh/state') return Response.json({ nodes: [{ id: demo ? 'simulated' : 'local', adapters: ['codex'] }], demo_mode: demo });
    return Response.json({ id: 'thread', title: 'Snapshot', messages: [], running: false });
  });
  await state.refreshMesh();
  state.selectCommander({ ...target, thread: 'thread', workspace: '' });
  const close = state.connectEvents(state.getState().epoch);
  t.after(close);
  await settle();
  let writes = 0;
  t.after(state.subscribeState(() => writes++));
  await link.send(frame(1, 'turn.delta', { delta: 'a' }) + frame(2, 'turn.delta', { delta: 'b' }));
  await settle();
  assert.equal(writes, 0);
  assert.equal(frames.size, 1);
  frames.values().next().value();
  assert.equal(writes, 1);
  const current = () => state.getThreadState(state.getState(), key);
  assert.equal(current().messages[0].text, 'ab');
  await link.send(frame(3, 'turn.delta', { delta: 'c' }) + frame(4, 'turn.approval_required', { request_id: 'approval' }));
  await settle();
  assert.equal(frames.size, 0);
  assert.equal(current().messages[0].text, 'abc');
  assert.equal(current().approvals[0].request_id, 'approval');
  const oldRead = state.eventVersion();
  await link.end();
  await settle();
  t.mock.timers.tick(500);
  await settle();
  assert.deepEqual(calls.slice(-3), ['/api/mesh/state', '/api/nodes/local/agents/codex/threads/thread', '/api/events']);
  assert.equal(current().detail.title, 'Snapshot');
  assert.deepEqual(current().approvals, []);
  state.saveDetail(key, { title: 'Old snapshot' }, oldRead, state.getState().epoch);
  assert.equal(current().detail.title, 'Snapshot');
  await link.send(frame(1, 'turn.delta', { delta: 'fresh' }));
  await settle();
  frames.values().next().value();
  assert.equal(current().messages[0].text, 'fresh');

  await state.changeDemo();
  close();
  assert.equal(state.getState().demo, true);
  assert.equal(state.getState().selection.thread, '');
  assert.deepEqual(current().messages, []);
  t.after(state.connectEvents(state.getState().epoch));
  await settle();
  assert.deepEqual(calls.slice(-3), ['/api/demo/toggle', '/api/mesh/state', '/api/events']);
});
