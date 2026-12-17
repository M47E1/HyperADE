import assert from 'node:assert/strict';
import { getEventListeners } from 'node:events';
import test from 'node:test';
import { setImmediate as settle } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const {
  uploadInChunks, DropInterrupted, DROP_CANCEL, readOutbox, shareDrop, revokeShare, dropDownloadPath, dropShareUrl,
  notifyDropShare, readClips, sendClip, deleteClip,
} = await import(routeApiUrl);
const file = new File(['abcdef'], 'sample.txt');
const id = 'ab'.repeat(16);
const node = 'desk';
const session = { session_id: id, size: file.size, name: file.name, node_id: node, chunk_size: 2 };
const receipt = { ok: true, name: file.name, node_id: node, size: file.size, saved_at: 1 };

function origin(t) {
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: new URL('http://localhost/?ticket=private#drop?token=secret') });
  t.after(() => saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location);
}

function mock(t, behavior) {
  origin(t);
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.match(url, /^\/api\/nodes\/desk\/drop\/(init|chunk|status|finish|cancel)$/);
    assert.equal(init.method, 'POST');
    const action = url.split('/').at(-1);
    calls.push(action);
    if (['status', 'cancel', 'finish'].includes(action)) assert.deepEqual(JSON.parse(init.body), { session_id: id });
    const value = await behavior(action, init);
    return value instanceof Response ? value : Response.json(value);
  });
  return calls;
}

test('Outbox grants use the receiver filename; download paths never inherit the entry query or fragment', async t => {
  origin(t);
  const name = 'report (2).txt', item = { share_id: id, source: 'drop', name, size: 6, expires_at: 10 };
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([init.method || 'GET', url, init.body && JSON.parse(init.body)]);
    return Response.json(init.method === 'POST' ? item : init.method === 'DELETE' ? { ok: true, file_removed: false } : { items: [item] });
  });
  assert.deepEqual(await shareDrop(node, name), item);
  assert.deepEqual((await readOutbox(node)).items, [item]);
  const path = '/api/nodes/desk/drop/download/' + id;
  assert.equal(dropDownloadPath(node, id), path);
  assert.equal(dropShareUrl(node, id), 'http://localhost' + path);
  assert.equal((await revokeShare(node, id)).file_removed, false);
  assert.deepEqual(calls, [
    ['POST', '/api/nodes/desk/drop/outbox/share', { source: 'drop', name }],
    ['GET', '/api/nodes/desk/drop/outbox', undefined],
    ['DELETE', '/api/nodes/desk/drop/outbox/' + id, undefined],
  ]);
});

test('Push posts only the grant ID, requires a queue acknowledgement and translates failures', async t => {
  origin(t);
  let response = Response.json({ queued: true }, { status: 202 });
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, '/api/nodes/desk/drop/outbox/' + id + '/notify');
    assert.equal(init.method, 'POST');
    assert.deepEqual(JSON.parse(init.body), {});
    return response;
  });
  await notifyDropShare(node, id);
  for (const [status, error, key] of [
    [409, 'notify_no_channels', 'dropPushNoChannels'], [409, 'notify_disabled', 'dropPushDisabled'],
    [403, 'drop_notify_local_only', 'dropPushLocalOnly'], [404, 'not_found', 'dropPushUnavailable'],
    [403, 'outbox_disabled_in_demo', 'dropDemo'], [503, 'notify_unavailable', 'dropPushBusy'],
    [502, 'node_request_failed', 'dropPushFailed'], [200, undefined, 'dropPushFailed'],
  ]) {
    response = Response.json({ error }, { status });
    await assert.rejects(notifyDropShare(node, id), { key });
  }
});

test('Clips preserve whitespace, cap UTF-8 bytes, and delete by id', async t => {
  origin(t);
  const text = '\n' + '😀'.repeat(16383) + '   ';
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([init.method || 'GET', url]);
    if (init.method === 'POST') {
      assert.deepEqual(JSON.parse(init.body), { text });
      return Response.json({ id, text });
    }
    return Response.json(init.method === 'DELETE' ? { ok: true } : { items: [{ id, text }] });
  });
  assert.throws(() => sendClip(text + 'x'), { key: 'clipLimit' });
  assert.throws(() => sendClip(' \n'), { key: 'clipLimit' });
  assert.deepEqual(await sendClip(text), { id, text });
  assert.deepEqual((await readClips()).items, [{ id, text }]);
  await deleteClip(id);
  assert.deepEqual(calls, [['POST', '/api/drop/clips'], ['GET', '/api/drop/clips'], ['DELETE', '/api/drop/clips/' + id]]);
});

async function loadQueue(t, demo = false, stateUrl) {
  return import(await moduleUrl('drop.ts', {
    './api': apiUrl, './routeApi': routeApiUrl,
    './state': stateUrl ?? `data:text/javascript,export const getState=()=>({epoch:0,demo:${demo}}),beginWrite=()=>()=>{},subscribeState=()=>{},deferredListeners=new Set();`,
  }) + '#' + encodeURIComponent(t.name));
}

test('Demo blocks queued uploads and panel writes before fetch', async t => {
  const queue = await loadQueue(t, true);
  const fetch = t.mock.method(globalThis, 'fetch', () => assert.fail('demo made a request'));
  assert.throws(() => queue.enqueue(node, node, [file], 0, { share: true }), { key: 'dropDemo' });
  await assert.rejects(queue.dropWrite(0, () => shareDrop(node, file.name)), { key: 'dropDemo' });
  await assert.rejects(queue.dropWrite(0, () => notifyDropShare(node, id)), { key: 'dropDemo' });
  await assert.rejects(queue.dropWrite(0, () => sendClip('hello')), { key: 'dropDemo' });
  assert.equal(fetch.mock.callCount(), 0);
});

test('Drop shares the shell SSE, filters nodes and unsubscribes without closing the stream', async t => {
  origin(t);
  const stateUrl = await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl, 'preact/compat': import.meta.resolve('preact/compat'),
  });
  const state = await import(stateUrl);
  const { watchDropUpdates } = await loadQueue(t, false, stateUrl);
  let stream;
  const fetch = t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    assert.equal(url, '/api/events');
    const body = new ReadableStream({ start(controller) { stream = controller; } });
    signal.addEventListener('abort', () => stream.close());
    return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
  });
  t.after(state.connectEvents(state.getState().epoch));
  let seq = 0;
  function send(type, node_id, payload = {}) {
    const event = { type, node_id, adapter_id: 'system', payload, seq: ++seq };
    stream.enqueue(new TextEncoder().encode('data: ' + JSON.stringify(event) + '\n\n'));
  }
  const seen = [];
  const close = watchDropUpdates('drop.outbox_updated', node, () => seen.push('outbox'));
  const closeClips = watchDropUpdates('drop.clip_added', 'hub', removed => seen.push(removed ?? 'clips'));
  send('drop.outbox_updated', 'peer');
  send('turn.block', node);
  send('drop.clip_added', 'hub');
  send('drop.outbox_updated', node);
  send('drop.clip_added', 'hub', { deleted: true, id });
  await settle();
  assert.deepEqual(seen, ['clips', 'outbox', id]);
  close();
  closeClips();
  send('drop.outbox_updated', node);
  send('drop.clip_added', 'hub');
  await settle();
  assert.equal(seen.length, 3);
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(fetch.mock.calls[0].arguments[1].signal.aborted, false);
});

test('Clips expire at the server timestamp without a new SSE frame', async t => {
  const { liveClips } = await loadQueue(t);
  t.mock.timers.enable({ apis: ['Date'], now: 1000 });
  const rows = [{ expires_at: 2.5 }, { expires_at: 1 }, { expires_at: 5 }];
  assert.deepEqual(liveClips(rows), [rows[0], rows[2]]);
  t.mock.timers.tick(1500);
  assert.deepEqual(liveClips(rows), [rows[2]]);
});

test('Only a visible paired Outbox polls, without overlapping reads or late updates after unmount', async t => {
  const { watchDropList } = await loadQueue(t);
  t.mock.timers.enable({ apis: ['setInterval'] });
  globalThis.document = { hidden: false };
  t.after(() => { delete globalThis.document; });
  const seen = [];
  let reads = 0, finish, pending;
  const read = async signal => {
    if (++reads === 3) {
      pending = signal;
      await new Promise(resolve => { finish = resolve; });
    }
    return { items: [reads] };
  };
  const show = rows => seen.push(...rows);
  const noError = message => assert.equal(message, '');
  const local = watchDropList(read, show, noError);
  await settle();
  t.mock.timers.tick(60_000);
  assert.equal(reads, 1);
  local();
  const close = watchDropList(read, show, noError, true);
  await settle();
  document.hidden = true;
  t.mock.timers.tick(60_000);
  assert.equal(reads, 2);
  document.hidden = false;
  t.mock.timers.tick(30_000);
  t.mock.timers.tick(60_000);
  assert.equal(reads, 3);
  close();
  assert.equal(pending.aborted, true);
  finish();
  await settle();
  t.mock.timers.tick(60_000);
  assert.equal(reads, 3);
  assert.deepEqual(seen, [1, 2]);
});

test('Only opted-in uploads share the final receipt name; a failed grant keeps the delivery intact', async t => {
  origin(t);
  const queue = await loadQueue(t);
  let uploads = 0;
  const names = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.endsWith('/init')) { uploads++; return Response.json({ ...session, chunk_size: 10 }); }
    if (url.endsWith('/chunk')) return Response.json({ ...session, ok: true, received: file.size });
    if (url.endsWith('/finish')) return Response.json({ ...receipt, name: 'final-' + uploads });
    assert.equal(url, '/api/nodes/desk/drop/outbox/share');
    names.push(JSON.parse(init.body).name);
    return names.length === 1 ? Response.json({ share_id: id }) : new Response(null, { status: 403 });
  });
  queue.enqueue(node, node, [file], 0);
  queue.enqueue(node, node, [file, file], 0, { share: true });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(names, ['final-2', 'final-3']);
  const rows = queue.getQueue();
  assert.deepEqual(rows.map(row => row.stage), ['done', 'done', 'done']);
  assert.deepEqual(rows.map(row => row.message?.key), [undefined, 'dropShared', 'dropNotShared']);
  assert.equal(rows[2].receipt.name, 'final-3');
});

test('A lost or malformed share receipt keeps delivery and asks to check the Outbox, never replays the grant', async t => {
  origin(t);
  const queue = await loadQueue(t);
  const responses = [
    () => { throw new TypeError('connection lost after share'); },
    () => new Response('{'),
    () => Response.json({ share_id: 'invalid' }),
    () => new Response(null, { status: 204 }),
    () => new Response(null, { status: 504 }),
  ];
  let grants = 0;
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/init')) return Response.json({ ...session, chunk_size: 10 });
    if (url.endsWith('/chunk')) return Response.json({ ...session, ok: true, received: file.size });
    if (url.endsWith('/finish')) return Response.json(receipt);
    assert.equal(url, '/api/nodes/desk/drop/outbox/share');
    return responses[grants++]();
  });
  queue.enqueue(node, node, responses.map(() => file), 0, { share: true });
  await settle();
  assert.equal(grants, responses.length);
  for (const row of queue.getQueue()) {
    assert.equal(row.stage, 'done');
    assert.deepEqual(row.receipt, receipt);
    assert.equal(row.message.key, 'dropShareUncertain');
  }
});

test('Remote chunks work without AbortSignal.any, allow two relay legs and release the timeout and listener', async t => {
  const descriptor = Object.getOwnPropertyDescriptor(AbortSignal, 'any');
  if (descriptor) {
    delete AbortSignal.any;
    t.after(() => Object.defineProperty(AbortSignal, 'any', descriptor));
  }
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const parent = new AbortController();
  const chunks = [];
  const calls = mock(t, (action, init) => {
    if (action === 'init') return { ...session, chunk_size: 10 };
    if (action === 'finish') return receipt;
    if (action === 'status') return { ...session, chunk_size: 10, ok: true, received: 0, busy: false };
    chunks.push(init.signal);
    if (chunks.length === 1) {
      return new Promise((_, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason)));
    }
    return { ...session, ok: true, received: file.size };
  });
  const upload = uploadInChunks(node, file, parent.signal, () => {}, undefined, { remote: true });
  await settle();
  t.mock.timers.tick(180_000);
  assert.equal(chunks[0].aborted, false);
  t.mock.timers.tick(15_000);
  await settle();
  assert.equal(chunks[0].reason.name, 'TimeoutError');
  t.mock.timers.tick(100);
  assert.deepEqual(await upload, receipt);
  assert.deepEqual(calls, ['init', 'chunk', 'status', 'chunk', 'finish']);
  t.mock.timers.tick(195_000);
  assert.equal(chunks[1].aborted, false);
  assert.equal(getEventListeners(parent.signal, 'abort').length, 0);
});

test('Remote cancellation propagates the original reason and does not retry a cancelled chunk', async t => {
  const parent = new AbortController();
  let chunk;
  const calls = mock(t, (action, init) => {
    if (action === 'init') return session;
    if (action === 'cancel') return { ok: true };
    chunk = init.signal;
    parent.abort(DROP_CANCEL);
    chunk.throwIfAborted();
  });
  await assert.rejects(uploadInChunks(node, file, parent.signal, () => {}, undefined, { remote: true }));
  assert.equal(chunk.reason, DROP_CANCEL);
  assert.deepEqual(calls, ['init', 'chunk', 'cancel']);
  assert.equal(getEventListeners(parent.signal, 'abort').length, 0);
});

test('lost chunk receipt uses bounded status polling and skips committed bytes', async t => {
  const sent = [], offsets = [];
  let busy = true;
  const calls = mock(t, (action, init) => {
    if (action === 'init') return session;
    if (action === 'status') {
      const result = { ...session, ok: true, busy, received: busy ? 0 : 2 };
      busy = false;
      return result;
    }
    if (action === 'finish') return receipt;
    const offset = Number(init.headers.get('X-HyperADE-Drop-Offset'));
    assert.equal(init.headers.get('X-HyperADE-Drop-Session'), id);
    offsets.push(offset);
    if (offset === 0) throw new TypeError('offline after commit');
    return { ...session, ok: true, received: offset + init.body.size };
  });
  assert.deepEqual(await uploadInChunks(node, file, new AbortController().signal, bytes => sent.push(bytes)), receipt);
  assert.deepEqual(calls, ['init', 'chunk', 'status', 'status', 'chunk', 'chunk', 'finish']);
  assert.deepEqual(offsets, [0, 2, 4]);
  assert.deepEqual(sent, [0, 2, 4, 6]);
});

const MiB = 2 ** 20;
const large = new File([new Uint8Array(19 * MiB)], file.name);
const largeSession = { ...session, size: large.size, chunk_size: 8 * MiB };
const largeReceipt = { ...receipt, size: large.size };

test('remote adaptation includes a phone reaching the Hub itself and non-loopback target transports', async t => {
  const { isRemoteDrop } = await loadQueue(t);
  const self = { id: node, transport: 'loopback' };
  const mesh = { self, local_setup: true };
  assert.equal(isRemoteDrop(self, mesh), false);
  assert.equal(isRemoteDrop(self, { ...mesh, local_setup: false }), true);
  assert.equal(isRemoteDrop({ id: 'peer' }, mesh), true);
  for (const transport of ['lan', 'tailscale', 'reverse_tunnel', 'ssh']) {
    assert.equal(isRemoteDrop({ id: node, transport }, mesh), true);
  }
});

test('manual resume rejects a receiver offset behind the last confirmed byte without resending it', async t => {
  const calls = mock(t, () => ({ ...largeSession, ok: true, busy: false, received: 0 }));
  await assert.rejects(uploadInChunks(node, large, new AbortController().signal, () => {}, id,
    { remote: true, chunkLimit: MiB, confirmed: 8 * MiB }), { key: 'invalidOffset' });
  assert.deepEqual(calls, ['status']);
});

test('remote chunks step down 8 → 2 → 1 MiB after consecutive failures, skipping lost acknowledgements', async t => {
  const chunks = [], progress = [];
  let received = 0;
  const calls = mock(t, (action, init) => {
    if (action === 'init') return largeSession;
    if (action === 'finish') return largeReceipt;
    if (action === 'status') return { ...largeSession, ok: true, busy: false, received };
    const offset = Number(init.headers.get('X-HyperADE-Drop-Offset'));
    chunks.push([offset / MiB, init.body.size / MiB]);
    switch (chunks.length) {
      case 2: throw new TypeError('offline');
      case 3: received += init.body.size; throw new DOMException('lost ack', 'TimeoutError');
      case 4: return new Response(null, { status: 408 });
      case 5: return new Response(null, { status: 504 });
    }
    received += init.body.size;
    return { ...largeSession, ok: true, received };
  });
  const result = await uploadInChunks(node, large, new AbortController().signal, n => progress.push(n / MiB), undefined, { remote: true });
  assert.deepEqual(result, largeReceipt);
  assert.deepEqual(chunks, [[0, 8], [8, 8], [8, 8], [16, 2], [16, 2], [16, 1], [17, 1], [18, 1]]);
  assert.deepEqual(progress, [0, 8, 8, 16, 16, 16, 17, 18, 19]);
  assert.equal(calls.filter(name => name === 'status').length, 4);
});

test('a manual queue resume keeps both the confirmed offset and the reduced remote chunk limit', async t => {
  const queue = await loadQueue(t);
  let online = false, received = 0, failures = 0;
  const chunks = [];
  const calls = mock(t, (action, init) => {
    if (action === 'init') return largeSession;
    if (action === 'finish') return largeReceipt;
    if (action === 'status') {
      if (!online && failures >= 2) throw new TypeError('offline');
      return { ...largeSession, ok: true, busy: false, received };
    }
    const offset = Number(init.headers.get('X-HyperADE-Drop-Offset'));
    chunks.push([offset / MiB, init.body.size / MiB]);
    if (!online && offset) { failures++; throw new TypeError('offline'); }
    received += init.body.size;
    return { ...largeSession, ok: true, received };
  });
  const finished = () => new Promise(resolve => {
    const stop = queue.subscribe(() => {
      if (['done', 'failed'].includes(queue.getQueue()[0].stage)) { stop(); resolve(queue.getQueue()[0]); }
    });
  });
  const first = finished();
  queue.enqueue(node, node, [large], 0, { remote: true });
  const row = await first;
  assert.equal(row.stage, 'failed');
  assert.equal(row.resumeSessionId, id);
  assert.equal(row.sent, 8 * MiB);
  online = true;
  const resumed = finished();
  queue.resume(row, 0);
  assert.deepEqual((await resumed).receipt, largeReceipt);
  assert.deepEqual(chunks.slice(3), [[8, 2], [10, 2], [12, 2], [14, 2], [16, 2], [18, 1]]);
  assert.equal(calls.filter(name => name === 'init').length, 1);
  assert.ok(!calls.includes('cancel'));
});

for (const remote of [true, false]) {
  test(remote ? 'busy responses do not count as weak network failures' : 'local transfers keep their 8 MiB chunks', async t => {
    const chunks = [];
    let received = 0;
    mock(t, (action, init) => {
      if (action === 'init') return largeSession;
      if (action === 'finish') return largeReceipt;
      if (action === 'status') return { ...largeSession, ok: true, busy: false, received };
      chunks.push(init.body.size / MiB);
      if (chunks.length < 3) return new Response(null, { status: remote ? 409 : 502 });
      received += init.body.size;
      return { ...largeSession, ok: true, received };
    });
    await uploadInChunks(node, large, new AbortController().signal, () => {}, undefined, { remote });
    assert.deepEqual(chunks, [8, 8, 8, 8, 3]);
  });
}

test('exhausted retries preserve the session; manual resume queries status and never initializes again', async t => {
  let online = false;
  const calls = mock(t, (action, init) => {
    if (action === 'init') return session;
    if (!online) throw new TypeError('offline');
    if (action === 'status') return { ...session, ok: true, busy: false, received: 4 };
    if (action === 'finish') return receipt;
    assert.equal(init.headers.get('X-HyperADE-Drop-Offset'), '4');
    return { ...session, ok: true, received: 6 };
  });
  let resumable;
  const signal = new AbortController().signal;
  await assert.rejects(uploadInChunks(node, file, signal, () => {}), error => {
    resumable = error.resumeSessionId;
    return error instanceof DropInterrupted && resumable === id;
  });
  assert.deepEqual(calls, ['init', 'chunk', 'status', 'status', 'status']);
  online = true;
  const offsets = [];
  assert.deepEqual(await uploadInChunks(node, file, signal, offset => offsets.push(offset), resumable), receipt);
  assert.deepEqual(calls.slice(-3), ['status', 'chunk', 'finish']);
  assert.deepEqual(offsets, [4, 6]);
});

test('lost finish receipt is uncertain, never auto-cancels or returns success', async t => {
  const calls = mock(t, action => {
    if (action === 'status') return { ...session, ok: true, busy: false, received: 6 };
    throw new TypeError('finish reply lost');
  });
  await assert.rejects(uploadInChunks(node, file, new AbortController().signal, () => {}, id), error =>
    !(error instanceof DropInterrupted) && /未确认/.test(error.message));
  assert.deepEqual(calls, ['status', 'finish']);
});

for (const explicit of [true, false]) {
  test(`aborted upload ${explicit ? 'cancels on explicit user action' : 'does not cancel on a mode abort'}`, async t => {
    const abort = new AbortController();
    const calls = mock(t, action => {
      if (action === 'init') return session;
      if (action === 'cancel') return { ok: true };
      abort.abort(explicit ? DROP_CANCEL : undefined);
      throw new TypeError('aborted');
    });
    await assert.rejects(uploadInChunks(node, file, abort.signal, () => {}));
    assert.deepEqual(calls, explicit ? ['init', 'chunk', 'cancel'] : ['init', 'chunk']);
  });
}

test('terminal chunk 4xx cancels once and does not offer a dead session', async t => {
  const calls = mock(t, action => action === 'init' ? session : action === 'cancel' ? { ok: true } : new Response(null, { status: 413 }));
  await assert.rejects(uploadInChunks(node, file, new AbortController().signal, () => {}), /413/);
  assert.deepEqual(calls, ['init', 'chunk', 'cancel']);
});

test('both queue views translate stored statuses at render time and keep server messages verbatim', async t => {
  const queue = await loadQueue(t);
  const raw = 'Receiver: {error} $&';
  let starts = 0, cancels = 0;
  mock(t, (action, init) => {
    if (action === 'init') {
      switch (++starts) {
        case 1: return new Promise((_, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason)));
        case 2: return session;
        case 3: return Response.json({ message: raw }, { status: 403 });
        case 4: throw new DropInterrupted(id);
      }
    }
    if (action === 'chunk') return { ...session, ok: true, received: Number(init.headers.get('X-HyperADE-Drop-Offset')) + init.body.size };
    if (action === 'finish') throw new TypeError('finish reply lost');
    if (action === 'cancel') return ++cancels === 1 ? Response.json({ message: raw }, { status: 409 }) : { ok: true };
    assert.fail(action);
  });
  queue.enqueue(node, node, [file, file, file, file, file], 0);
  await queue.cancel(queue.getQueue()[1], 0);
  await queue.cancel(queue.getQueue()[0], 0);
  await new Promise(resolve => setImmediate(resolve));
  const rows = queue.getQueue();
  assert.deepEqual(rows.map(row => row.message), [
    { key: 'localStop' }, { key: 'notStarted' }, { key: 'uncertain' }, raw, { key: 'interrupted' },
  ]);
  await queue.cancel(rows[4], 0);
  const failedCancel = queue.getQueue()[4];
  assert.deepEqual(failedCancel.message, { key: 'cancelUnknown', params: { error: raw } });
  await queue.cancel(failedCancel, 0);
  const cancelled = queue.getQueue()[4];
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    assert.deepEqual(rows.map(queue.jobMessage), [i18n.t('localStop'), i18n.t('notStarted'), i18n.t('uncertain'), raw, i18n.t('interrupted')]);
    assert.equal(queue.jobMessage(failedCancel), i18n.t('cancelUnknown', { error: raw }));
    assert.equal(queue.jobMessage(cancelled), i18n.t('cancelAck'));
  }
});
