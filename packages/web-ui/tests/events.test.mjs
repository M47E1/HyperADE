import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, moduleUrl, typesUrl } from './load.mjs';
const { watchEvents, installSessionRecovery } = await import(apiUrl);
const settle = async () => { await setImmediate(); await setImmediate(); };
const event = (seq, type, payload = {}) => ({ seq, type, payload, node_id: 'local', adapter_id: 'codex', thread_id: 'thread' });
const frame = (seq, type, payload) => `data: ${JSON.stringify(event(seq, type, payload))}\n\n`;
const loadState = (name = '') => moduleUrl('state.ts', {
  './api': apiUrl, './types': typesUrl,
}, source => source + '\n// ' + name).then(url => import(url));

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

test('SSE 401 renews without a resource observer and resets backoff while retaining the cursor', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const calls = [];
  t.after(installSessionRecovery(async () => { calls.push('renew'); return true; }));
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    calls.push(url);
    if (calls.length === 1) return new Response(null, { status: 503 });
    if (calls.length === 2) return new Response(null, { status: 401 });
    return stream(signal).response;
  });
  t.after(watchEvents(() => {}, () => {}, async () => {}, 17));
  await settle();
  const url = '/api/events?since=17';
  assert.deepEqual(calls, [url]);
  t.mock.timers.tick(500);
  await settle();
  assert.deepEqual(calls, [url, url, 'renew']);
  t.mock.timers.tick(500);
  await settle();
  assert.deepEqual(calls, [url, url, 'renew', url]);
});

test('SSE heartbeat formats extend idle time without moving the replay cursor', async t => {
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
  assert.deepEqual(urls, ['/api/events', '/api/events?since=1']);
});

test('Wave 1B turn and threadless Drop events pass the SSE allowlist without admitting unknown types', async t => {
  const seen = [];
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => (link = stream(signal)).response);
  t.after(watchEvents(e => seen.push(e), () => {}, async () => {}));
  await settle();
  const payload = { turn_id: 't', op: 'append', block: { kind: 'thinking', text: 'check' } };
  const types = ['turn.block', 'turn.metrics', 'turn.checkpoint', 'drop.clip_added', 'drop.outbox_updated'];
  const rows = types.map((type, i) => ({ ...event(i + 1, type, i ? {} : payload),
    ...(type.startsWith('drop.') && { thread_id: undefined }) }));
  await link.send(frame(100, 'turn.unknown') + rows.map(row => 'data: ' + JSON.stringify(row) + '\n\n').join(''));
  await settle();
  assert.deepEqual(seen.map(row => row.type), types);
  assert.deepEqual(seen[0].payload, payload);
});

test('Drop events without a thread survive replay and advance the reconnect cursor', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const seen = [], urls = [];
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    urls.push(url);
    return (link = stream(signal)).response;
  });
  t.after(watchEvents((row, replay) => seen.push([row.type, replay]), () => {}, async () => {}, 5));
  await settle();
  await link.end();
  await settle();
  t.mock.timers.tick(500);
  await settle();
  for (const [seq, type, node_id] of [[6, 'drop.clip_added', 'hub'], [7, 'drop.outbox_updated', 'local']]) {
    const row = { seq, type, node_id, adapter_id: 'system', ts: '2026-12-01T00:00:00Z', payload: {} };
    await link.send('id: ' + seq + '\ndata: ' + JSON.stringify(row) + '\n\n');
  }
  await link.end();
  await settle();
  assert.deepEqual(seen, [['drop.clip_added', true], ['drop.outbox_updated', true]]);
  t.mock.timers.tick(500);
  await settle();
  assert.equal(urls.at(-1), '/api/events?since=7');
});

test('mesh events add and remove peers from the live snapshot without a reload', async t => {
  Object.assign(globalThis, { location: { hash: '#topology', origin: 'http://example.test' } });
  t.after(() => { delete globalThis.location; });
  const state = await loadState('mesh updates');
  const self = { id: 'local', name: 'Local', online: true, adapters: [] };
  const peer = { id: 'peer', name: 'Peer', online: true, adapters: [] };
  let nodes = [self];
  let reads = 0;
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    if (url.startsWith('/api/events')) return (link = stream(signal)).response;
    assert.equal(url, '/api/mesh/state');
    reads++;
    return Response.json({ self, nodes, demo_mode: false, event_cursor: reads - 1 });
  });
  await state.refreshMesh();
  const close = state.connectEvents(state.getState().epoch);
  t.after(close);
  await settle();
  assert.deepEqual(state.getState().nodes.map(row => row.id), ['local']);
  nodes = [self, peer];
  await link.send(frame(1, 'mesh.updated'));
  await settle();
  assert.deepEqual(state.getState().nodes.map(row => row.id), ['local', 'peer']);
  nodes = [self];
  await link.send(frame(2, 'mesh.updated'));
  await settle();
  assert.deepEqual(state.getState().nodes.map(row => row.id), ['local']);
  assert.equal(reads, 3);
});

test('only valid Hub pairing SSE frames reach subscribers, without a separate event connection', async t => {
  Object.assign(globalThis, { location: { hash: '#topology', origin: 'http://example.test' } });
  t.after(() => { delete globalThis.location; });
  const state = await loadState('pairing updates');
  let link, connections = 0;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    if (url.startsWith('/api/events')) { connections++; return (link = stream(signal)).response; }
    return Response.json({ nodes: [], demo_mode: false, event_cursor: 1 });
  });
  await state.refreshMesh();
  const close = state.connectEvents(state.getState().epoch);
  t.after(close);
  const seen = [];
  const unsubscribe = state.subscribePeerPaired((peer, seq) => seen.push([peer, seq]));
  t.after(unsubscribe);
  await settle();
  const frameFromHub = (seq, payload) => 'data: ' + JSON.stringify({
    type: 'mesh.peer_paired', seq, node_id: 'hub', adapter_id: 'system', payload,
  }) + '\n\n';
  const paired = { challenge_id: '1'.repeat(32), node_id: 'desktop', name: '配对电脑' };
  await link.send(frame(2, 'mesh.peer_paired', paired));
  await link.send(frameFromHub(3, { node_id: 'desktop', name: 1 }));
  await link.send(frameFromHub(4, paired));
  await settle();
  assert.deepEqual(seen, [[paired, 4]]);
  assert.equal(connections, 1);
  unsubscribe();
  await link.send(frameFromHub(5, paired));
  await settle();
  assert.equal(seen.length, 1);
});

test('auth recovery retries a pre-dispatch 401 once, never a 403 or generic server failure', async t => {
  const { apiFetch, installSessionRecovery } = await import(apiUrl);
  Object.assign(globalThis, { location: { hash: '#topology', origin: 'http://example.test' } });
  t.after(() => { delete globalThis.location; });
  let calls = 0, recovered = 0, status = 401;
  const remove = installSessionRecovery(async () => { recovered++; return true; });
  t.after(remove);
  const body = '{"x":1}';
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    calls++;
    assert.equal(path, '/api/test');
    assert.equal(init.body, body);
    return Response.json({ error: 'authentication_required' }, { status });
  });
  await assert.rejects(apiFetch('/api/test', { method: 'POST', body }), /authentication_required/);
  assert.equal(calls, 2);
  for (const code of [403, 500]) {
    status = code;
    await assert.rejects(apiFetch('/api/test', { method: 'POST', body }));
  }
  assert.equal(calls, 4);
  assert.equal(recovered, 1);
});

test('update push is dispatched only for the local-capable session and Hub envelope', async t => {
  const win = new EventTarget();
  Object.assign(globalThis, { window: win, location: { hash: '#topology', origin: 'http://example.test' } });
  t.after(() => { delete globalThis.location; delete globalThis.window; });
  const state = await loadState('update push');
  let link, local = false;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    if (url.startsWith('/api/events')) return (link = stream(signal)).response;
    return Response.json({ nodes: [], demo_mode: false, can_check_update: local });
  });
  await state.refreshMesh();
  const close = state.connectEvents(state.getState().epoch);
  t.after(close);
  const seen = [];
  win.addEventListener('system.update_available', event => seen.push(event.detail.latest_version));
  const hubFrame = seq => 'data: ' + JSON.stringify({
    seq, type: 'system.update_available', node_id: 'hub', adapter_id: 'system', payload: { latest_version: '1.2.3' },
  }) + '\n\n';
  await settle();
  await link.send(hubFrame(1));
  await settle();
  assert.deepEqual(seen, []);
  local = true;
  await state.refreshMesh();
  await link.send(frame(2, 'system.update_available', { latest_version: '9.9.9' }));
  await link.send(hubFrame(3));
  await settle();
  assert.deepEqual(seen, ['1.2.3']);
});
test('visibility and online wake immediately, preserve replay, and remove listeners on close', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const doc = Object.assign(new EventTarget(), { visibilityState: 'hidden' });
  const win = new EventTarget();
  Object.assign(globalThis, { document: doc, window: win });
  t.after(() => { delete globalThis.document; delete globalThis.window; });
  const calls = [], signals = [];
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    calls.push(url); signals.push(signal);
    return (link = stream(signal)).response;
  });
  const close = watchEvents(() => {}, () => {}, async () => { calls.push('snapshot'); });
  t.after(close);
  await settle();
  doc.dispatchEvent(new Event('visibilitychange'));
  assert.deepEqual(calls, ['/api/events']);
  await link.send(frame(7, 'turn.delta', { delta: 'a' }));
  doc.visibilityState = 'visible';
  doc.dispatchEvent(new Event('visibilitychange'));
  win.dispatchEvent(new Event('online'));
  await settle();
  assert.equal(signals[0].aborted, true);
  assert.deepEqual(calls.slice(1), ['snapshot', '/api/events?since=7']);
  win.dispatchEvent(new Event('online'));
  await settle();
  assert.deepEqual(calls.slice(3), ['snapshot', '/api/events?since=7']);
  close();
  win.dispatchEvent(new Event('online'));
  doc.dispatchEvent(new Event('visibilitychange'));
  assert.equal(calls.length, 5);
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

test('a rejected cursor resumes from the snapshot event_cursor returned by recover', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const calls = [];
  const replays = [];
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    calls.push(url);
    return calls.length === 1 ? new Response(null, { status: 409 }) : (link = stream(signal)).response;
  });
  const close = watchEvents((ev, replay) => replays.push([ev.seq, ev.type, replay]), () => {}, async () => {
    calls.push('snapshot');
    return 950;
  }, 900);
  t.after(close);
  await settle();
  t.mock.timers.tick(500);
  await settle();
  assert.deepEqual(calls, ['/api/events?since=900', 'snapshot', '/api/events?since=950']);
  await link.send(frame(951, 'turn.approval_required', { request_id: 'ap-951' }));
  await settle();
  assert.deepEqual(replays, [[951, 'turn.approval_required', true]]);
});

test('structured events advance the cursor without splitting frames or expiring pending approvals', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let link, paint;
  const urls = [];
  Object.assign(globalThis, {
    location: { hash: '', origin: 'http://example.test' },
    requestAnimationFrame: fn => { paint = fn; return 1; },
    cancelAnimationFrame: () => {},
  });
  t.after(() => {
    for (const name of ['location', 'requestAnimationFrame', 'cancelAnimationFrame']) delete globalThis[name];
  });
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    if (url.startsWith('/api/events')) {
      urls.push(url);
      return (link = stream(signal)).response;
    }
    if (url === '/api/mesh/state') return Response.json({ nodes: [{ id: 'local', adapters: ['codex'] }] });
    return Response.json({ id: 'thread', messages: [] });
  });
  const state = await loadState('wave 1b');
  await state.refreshMesh();
  const key = state.threadKey({ node: 'local', adapter: 'codex' }, 'thread');
  const current = () => state.getThreadState(state.getState(), key);
  const epoch = state.getState().epoch;
  t.after(state.connectEvents(epoch));
  await settle();
  let writes = 0;
  t.after(state.subscribeState(() => writes++));
  const block = { turn_id: 't', op: 'append', block: { kind: 'text', text: 'x' } };
  await link.send(Array.from({ length: 200 }, (_, i) =>
    frame(2 * i + 1, 'turn.delta', { delta: 'x' }) + frame(2 * i + 2, 'turn.block', block)).join(''));
  await settle();
  assert.equal(writes, 0);
  paint();
  assert.equal(writes, 1);
  assert.equal(current().messages[0].text, 'x'.repeat(200));
  const readAt = state.eventVersion();
  await link.send(frame(401, 'turn.block', block) + frame(402, 'turn.metrics') + frame(403, 'turn.checkpoint') +
    frame(404, 'drop.clip_added') + frame(405, 'drop.outbox_updated'));
  await settle();
  assert.equal(writes, 1);
  state.saveDetail(key, { messages: [], pending_approvals: [{ request_id: 'pending' }] }, readAt, epoch);
  assert.equal(current().approvals[0].request_id, 'pending');
  await link.end();
  await settle();
  t.mock.timers.tick(500);
  await settle();
  assert.equal(urls.at(-1), '/api/events?since=405');
  const toolOnly = { role: 'assistant', text: '', blocks: [{ kind: 'thinking', text: 'check' }] };
  const answer = { role: 'assistant', text: 'answer' };
  assert.deepEqual(state.visibleMessages([toolOnly, answer], undefined, []), [answer]);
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
  const state = await loadState();
  const target = { node: 'local', adapter: 'codex' };
  const key = state.threadKey(target, 'thread');
  const calls = [];
  let demo = false;
  let otherApprovals = [];
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal, body } = {}) => {
    calls.push(url);
    if (url.startsWith('/api/events')) return (link = stream(signal)).response;
    if (url === '/api/demo/toggle') {
      demo = JSON.parse(body).enabled;
      return Response.json({ enabled: demo });
    }
    if (url === '/api/mesh/state') return Response.json({ nodes: [{ id: demo ? 'simulated' : 'local', adapters: ['codex'] }], demo_mode: demo });
    if (url.endsWith('/threads/other')) return Response.json({ id: 'other', title: 'Other', messages: [], running: true, pending_approvals: otherApprovals, turn_seq: 2 });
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
  assert.deepEqual(calls.slice(-3), ['/api/mesh/state', '/api/nodes/local/agents/codex/threads/thread', '/api/events?since=4']);
  assert.equal(current().detail.title, 'Snapshot');
  assert.deepEqual(current().approvals, []);
  state.saveDetail(key, { title: 'Old snapshot' }, oldRead, state.getState().epoch);
  assert.equal(current().detail.title, 'Snapshot');
  await link.send(frame(5, 'turn.delta', { delta: 'fresh' }));
  await settle();
  frames.values().next().value();
  assert.equal(current().messages[0].text, 'fresh');

  const other = state.threadKey(target, 'other');
  const repeat = { request_id: 'approval-2', summary: 'Confirm?' };
  otherApprovals = [repeat];
  state.saveDetail(other, { id: 'other', title: 'Other', messages: [], pending_approvals: [repeat], turn_seq: 0 }, state.eventVersion(), state.getState().epoch);
  assert.equal(state.getState().pendingApprovals, 1);
  assert.equal(state.waitingElsewhere(state.getState()), other);
  const slowRead = state.eventVersion();
  state.saveReceipt(target, { thread_id: 'other', status: 'running', turn_seq: 1 }, 'New', 'request', slowRead);
  state.saveDetail(other, { id: 'other', title: 'Older', messages: [], turn_seq: 0 }, slowRead, state.getState().epoch);
  assert.equal(state.getThreadState(state.getState(), other).detail.turn_seq, 1);

  await link.end();
  await settle();
  t.mock.timers.tick(500);
  await settle();
  assert.ok(calls.includes('/api/nodes/local/agents/codex/threads/other'));
  assert.equal(state.getThreadState(state.getState(), other).detail.turn_seq, 2);
  assert.equal(state.getState().pendingApprovals, 1);

  await state.changeDemo();
  close();
  assert.equal(state.getState().demo, true);
  assert.equal(state.getState().selection.thread, '');
  assert.deepEqual(current().messages, []);
  t.after(state.connectEvents(state.getState().epoch));
  await settle();
  assert.deepEqual(calls.slice(-3), ['/api/demo/toggle', '/api/mesh/state', '/api/events']);
});

test('Stop and Steer wait for detail, then send the sequence or support a legacy node', async t => {
  globalThis.location = { hash: '', origin: 'http://example.test' };
  t.after(() => { delete globalThis.location; });
  const state = await loadState('control');
  const target = { node: 'local', adapter: 'codex' };
  const key = state.threadKey(target, 'thread');
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, { body }) => {
    requests.push([url.split('/').at(-1), JSON.parse(body)]);
    return Response.json({ ok: true });
  });
  for (const action of ['stop', 'steer']) {
    assert.throws(() => state.controlSelectedTurn(target, 'thread', action), /会话详情/);
  }
  assert.deepEqual(requests, []);
  state.saveDetail(key, { messages: [], turn_seq: 0 }, state.eventVersion(), 0);
  await state.controlSelectedTurn(target, 'thread', 'steer', '继续');
  await state.controlSelectedTurn(target, 'thread', 'stop');
  state.saveDetail(key, { messages: [] }, state.eventVersion(), 0);
  await state.controlSelectedTurn(target, 'thread', 'stop');
  await state.controlSelectedTurn(target, 'thread', 'steer', '继续');
  assert.deepEqual(requests, [
    ['steer', { text: '继续', expected_turn_seq: 0 }], ['stop', { expected_turn_seq: 0 }],
    ['stop', {}], ['steer', { text: '继续' }],
  ]);
});

test('reconnect folds replayed suffix into the recovered message and keeps live repeats', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let animate;
  Object.assign(globalThis, {
    location: { hash: '', origin: 'http://example.test' },
    requestAnimationFrame: fn => { animate = fn; return 1; },
    cancelAnimationFrame: () => { animate = undefined; },
  });
  t.after(() => {
    for (const name of ['location', 'requestAnimationFrame', 'cancelAnimationFrame']) delete globalThis[name];
  });
  const state = await loadState('replay');
  const target = { node: 'local', adapter: 'codex' };
  const key = state.threadKey(target, 'thread');
  const snapshot = [{ role: 'user', text: '开始' }, { role: 'assistant', text: '甲乙' }];
  let link;
  t.mock.method(globalThis, 'fetch', async (url, { signal } = {}) => {
    if (url.startsWith('/api/events')) return (link = stream(signal)).response;
    if (url === '/api/mesh/state') return Response.json({ nodes: [{ id: 'local', adapters: ['codex'] }] });
    return Response.json({ id: 'thread', messages: snapshot, running: true });
  });
  await state.refreshMesh();
  state.selectCommander({ ...target, thread: 'thread', workspace: '' });
  t.after(state.connectEvents(0));
  await settle();
  await link.send(frame(1, 'turn.delta', { delta: '甲' }));
  await link.end();
  await settle();
  t.mock.timers.tick(500);
  await settle();
  const rows = () => {
    const live = state.getThreadState(state.getState(), key);
    return state.visibleMessages(live.detail.messages, live.prompt, live.messages).map(row => row.text);
  };
  await link.send(frame(2, 'turn.delta', { delta: '乙' }));
  await settle();
  animate();
  assert.deepEqual(rows(), ['开始', '甲乙']);
  await link.send(frame(3, 'turn.delta', { delta: '丙' }) + 'event: heartbeat\n\n' +
    frame(4, 'turn.delta', { delta: '丙' }));
  await settle();
  animate();
  assert.deepEqual(rows(), ['开始', '甲乙丙丙']);

  await link.send(frame(5, 'turn.approval_required', { request_id: 'remote' }));
  await settle();
  assert.equal(state.getState().pendingApprovals, 1);
  await link.send(frame(6, 'thread.updated', { resolved_approval_id: 'remote' }));
  await settle();
  assert.equal(state.getState().pendingApprovals, 0);
  assert.deepEqual(state.getThreadState(state.getState(), key).approvals, []);
  await link.send(frame(7, 'turn.approval_required', { request_id: 'remote' }));
  await settle();
  state.saveDetail(key, { messages: snapshot, pending_approvals: [{ request_id: 'remote' }] }, state.eventVersion(), 0);
  assert.equal(state.getState().pendingApprovals, 0);
  assert.deepEqual(state.getThreadState(state.getState(), key).dismissed, ['remote']);
});

test('saveReceipt ignores stale turn_seq and older turn_id after newer events', async t => {
  Object.assign(globalThis, { location: { hash: '', origin: 'http://example.test' } });
  t.after(() => { delete globalThis.location; });
  let link;
  let threadDetail = { id: 't4', messages: [], turn_seq: 1, node_instance_id: 'i2', running: false };
  const detailCalls = [];
  t.mock.method(globalThis, 'fetch', async (url, { signal } = {}) => {
    if (url.startsWith('/api/events')) return (link = stream(signal)).response;
    if (url.includes('/threads/')) { detailCalls.push(url); return Response.json(threadDetail); }
    return Response.json({ nodes: [{ id: 'local', adapters: ['codex'] }], event_cursor: 0 });
  });
  const state = await loadState('stale receipt');
  const target = { node: 'local', adapter: 'codex' };
  const key = state.threadKey(target, 't');
  const live = () => state.getThreadState(state.getState(), key);
  const beforeA = state.eventVersion();
  const beforeB = state.eventVersion();
  state.saveReceipt(target, { thread_id: 't', turn_id: 'b', status: 'running', turn_seq: 3 }, 'B', 'reqB', beforeB);
  state.saveReceipt(target, { thread_id: 't', turn_id: 'a', status: 'completed', turn_seq: 2 }, 'A', 'reqA', beforeA);
  assert.equal(live().turn, 'b');
  assert.equal(live().turnSeq, 3);
  assert.equal(live().prompt, 'B');
  assert.equal(live().running, true);
  // Newer SSE turn_id blocks an out-of-order receipt even when turn_seq is omitted.
  await state.refreshMesh();
  t.after(state.connectEvents(state.getState().epoch));
  await settle();
  const beforeOld = state.eventVersion();
  await link.send(frame(1, 'turn.started', { thread_id: 't2', turn_id: 'new' }));
  // send helper uses thread_id: 'thread'
  const k2 = state.threadKey(target, 'thread');
  await settle();
  state.saveReceipt(target, { thread_id: 'thread', turn_id: 'old', status: 'completed', turn_seq: 1 }, 'Old', 'rOld', beforeOld);
  assert.equal(state.getThreadState(state.getState(), k2).turn, 'new');
  assert.equal(state.getThreadState(state.getState(), k2).turnSeq, undefined);

  // (a) Strictly newer turn_seq is accepted even when older receipt already updated runningVersion.
  const k3 = state.threadKey(target, 't3');
  const before = state.eventVersion();
  state.saveReceipt(target, { thread_id: 't3', turn_id: 'a', status: 'running', turn_seq: 2, node_instance_id: 'i1' }, 'A', 'rA', before);
  state.saveReceipt(target, { thread_id: 't3', turn_id: 'b', status: 'running', turn_seq: 3, node_instance_id: 'i1' }, 'B', 'rB', before);
  assert.equal(state.getThreadState(state.getState(), k3).turn, 'b');
  assert.equal(state.getThreadState(state.getState(), k3).turnSeq, 3);
  // Same turn_seq with different turn_id on same instance is rejected.
  state.saveReceipt(target, { thread_id: 't3', turn_id: 'c', status: 'running', turn_seq: 3, node_instance_id: 'i1' }, 'C', 'rC', before);
  assert.equal(state.getThreadState(state.getState(), k3).turn, 'b');

  // (b) Instance mismatch does not blindly overwrite; it triggers refreshThread and defers to saveDetail.
  const k4 = state.threadKey(target, 't4');
  state.saveDetail(k4, { id: 't4', messages: [], turn_seq: 7, node_instance_id: 'i1', running: true, pending_approvals: [{ request_id: 'old-ap' }] }, state.eventVersion(), state.getState().epoch);
  detailCalls.length = 0;
  threadDetail = { id: 't4', messages: [], turn_seq: 1, node_instance_id: 'i2', running: false };
  state.saveReceipt(target, { thread_id: 't4', turn_id: 'fresh', status: 'running', turn_seq: 1, node_instance_id: 'i2' }, 'F', 'rF', before);
  // Before authoritative refresh resolves, i1 stays intact.
  assert.equal(state.getThreadState(state.getState(), k4).inst, 'i1');
  assert.equal(detailCalls.length, 1);
  await settle();
  // Authoritative saveDetail switches to i2 and clears stale turn/approvals; i2 receipt is then accepted.
  assert.equal(state.getThreadState(state.getState(), k4).inst, 'i2');
  assert.equal(state.getThreadState(state.getState(), k4).turnSeq, 1);
  assert.deepEqual(state.getThreadState(state.getState(), k4).approvals, []);
  state.saveReceipt(target, { thread_id: 't4', turn_id: 'fresh', status: 'running', turn_seq: 1, node_instance_id: 'i2' }, 'F', 'rF', before);
  assert.equal(state.getThreadState(state.getState(), k4).turn, 'fresh');
  // (a2) While i2 is active, a late i1 receipt does NOT overwrite i2 and triggers refreshThread.
  threadDetail = { id: 't4', messages: [], turn_seq: 1, node_instance_id: 'i2', running: true };
  state.saveReceipt(target, { thread_id: 't4', turn_id: 'stale', status: 'completed', turn_seq: 9, node_instance_id: 'i1' }, 'S', 'rS', before);
  assert.equal(state.getThreadState(state.getState(), k4).inst, 'i2');
  assert.equal(state.getThreadState(state.getState(), k4).turn, 'fresh');
  assert.equal(detailCalls.length, 2);
  await settle();

  // (c) Receipt omitting turn_id after SSE turn.started preserves SSE turn_id and stores turn_seq.
  const beforeSse = state.eventVersion();
  await link.send(frame(2, 'turn.started', { turn_id: 't1' }));
  await settle();
  state.saveReceipt(target, { thread_id: 'thread', status: 'running', turn_seq: 4 }, 'P', 'rP', beforeSse);
  assert.equal(state.getThreadState(state.getState(), k2).turn, 't1');
  assert.equal(state.getThreadState(state.getState(), k2).turnSeq, 4);

  // Rev-B R1b #5: cross-instance saveDetail with old.version > readAt preserves live approval & triggers bounded re-read;
  // with old.version <= readAt clears old dismissed IDs so reused request_id on i2 is visible.
  const k5 = state.threadKey(target, 't5');
  state.saveDetail(k5, { id: 't5', messages: [], turn_seq: 1, node_instance_id: 'i1', pending_approvals: [{ request_id: 'ap-1' }] }, state.eventVersion(), state.getState().epoch);
  state.dismissApproval(k5, 'ap-1', state.getState().epoch);
  assert.deepEqual(state.getThreadState(state.getState(), k5).approvals, []);
  // Stale swap (readAt < old.version): preserve live approval on thread & trigger bounded refreshThread retry.
  const k6 = state.threadKey(target, 't6');
  const staleRead = state.eventVersion();
  state.saveDetail(k6, { id: 't6', messages: [], turn_seq: 1, node_instance_id: 'i1', pending_approvals: [{ request_id: 'live-ap' }] }, staleRead, state.getState().epoch);
  // Bump old.version above staleRead via SSE on 'thread' — test directly via saveDetail return value & refreshThread.
  await link.send(frame(3, 'turn.started', { turn_id: 'live-t' }));
  await settle();
  const threadReadBefore = state.eventVersion();
  state.saveDetail(k2, { id: 'thread', messages: [], turn_seq: 4, node_instance_id: 'i1', pending_approvals: [{ request_id: 'live-ap' }] }, threadReadBefore, state.getState().epoch);
  await link.send(frame(4, 'turn.approval_required', { request_id: 'newer-ap' }));
  await settle();
  assert.equal(state.saveDetail(k2, { id: 'thread', messages: [], turn_seq: 1, node_instance_id: 'i2', pending_approvals: [] }, threadReadBefore, state.getState().epoch), true);
  assert.equal(state.getThreadState(state.getState(), k2).inst, 'i1');
  assert.ok(state.getThreadState(state.getState(), k2).approvals.some(a => a.request_id === 'newer-ap'));
  // Fresh swap (old.version <= readAt) clears old dismissed IDs so reused 'ap-1' on i2 is kept.
  assert.equal(state.saveDetail(k5, { id: 't5', messages: [], turn_seq: 1, node_instance_id: 'i2', pending_approvals: [{ request_id: 'ap-1' }] }, state.eventVersion(), state.getState().epoch), undefined);
  assert.equal(state.getThreadState(state.getState(), k5).inst, 'i2');
  assert.deepEqual(state.getThreadState(state.getState(), k5).dismissed, []);
  assert.deepEqual(state.getThreadState(state.getState(), k5).approvals.map(a => a.request_id), ['ap-1']);
  // refreshThread retries swap at most 2 times (3 total fetches) when readAt stays behind old.version.
  detailCalls.length = 0;
  threadDetail = { id: 'thread', messages: [], turn_seq: 1, node_instance_id: 'i2', pending_approvals: [] };
  const origFetch = globalThis.fetch;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const res = await origFetch(url, init);
    if (String(url).includes('/threads/thread')) {
      await link.send(frame(10 + detailCalls.length, 'turn.started', { turn_id: 'bump-' + detailCalls.length }));
      await settle();
    }
    return res;
  });
  await state.refreshThread(target, 'thread', state.getState().epoch, new AbortController().signal);
  await settle();
  await settle();
  assert.equal(detailCalls.length, 3);
});
