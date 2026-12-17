import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, moduleUrl } from './load.mjs';

const { combineSignals, uploadInChunks, DropInterrupted, DROP_CANCEL } =
  await import(await moduleUrl('dropApi.ts', { './api': apiUrl }));
const file = new File(['abcdef'], 'sample.txt');
const id = 'ab'.repeat(16);
const node = 'desk';
const session = { session_id: id, size: file.size, name: file.name, node_id: node, chunk_size: 2 };
const receipt = { ok: true, name: file.name, node_id: node, size: file.size, saved_at: 1 };

function mock(t, behavior) {
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  t.after(() => saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location);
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

function withoutSignalAny(t) {
  const original = Object.getOwnPropertyDescriptor(AbortSignal, 'any');
  Object.defineProperty(AbortSignal, 'any', { configurable: true, value: undefined });
  t.after(() => Object.defineProperty(AbortSignal, 'any', original));
}

test('combined-signal fallback forwards abort reasons and removes listeners on abort and on disposal', t => {
  withoutSignalAny(t);
  const parents = [new AbortController(), new AbortController()];
  const a = t.mock.method(parents[0].signal, 'removeEventListener');
  const b = t.mock.method(parents[1].signal, 'removeEventListener');
  const combined = combineSignals(parents.map(parent => parent.signal));
  parents[1].abort(DROP_CANCEL);
  assert.equal(combined.signal.aborted, true);
  assert.equal(combined.signal.reason, DROP_CANCEL);
  assert.equal(a.mock.callCount(), 1);
  assert.equal(b.mock.callCount(), 1);
  combined.dispose();
  assert.equal(a.mock.callCount(), 1);
  const alreadyAborted = combineSignals(parents.map(parent => parent.signal));
  assert.equal(alreadyAborted.signal.reason, DROP_CANCEL);
  assert.equal(a.mock.callCount(), 2);
  const disposed = combineSignals([parents[0].signal]);
  disposed.dispose();
  assert.equal(a.mock.callCount(), 3);
  parents[0].abort();
  assert.equal(disposed.signal.aborted, false);
});

test('lost chunk receipt uses bounded status polling and skips committed bytes without AbortSignal.any', async t => {
  withoutSignalAny(t);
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
    !(error instanceof DropInterrupted) && /completion unconfirmed/.test(error.message));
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

test('8 MiB steps down to 2 MiB then 1 MiB, resuming from the confirmed offset', async t => {
  const mib = 2 ** 20;
  const large = new File([new Uint8Array(11 * mib)], 'large.bin');
  const info = { ...session, name: large.name, size: large.size, chunk_size: 16 * mib };
  const saved = { ...receipt, name: large.name, size: large.size };
  let committed = 0;
  const chunks = [], progress = [];
  const calls = mock(t, (action, init) => {
    if (action === 'init') return info;
    if (action === 'status') return { ...info, ok: true, busy: false, received: committed };
    if (action === 'finish') {
      assert.equal(committed, large.size);
      return saved;
    }
    const offset = Number(init.headers.get('X-HyperADE-Drop-Offset'));
    chunks.push([offset / mib, init.body.size / mib]);
    assert.equal(offset, committed);
    if (chunks.length === 1) {
      committed = 8 * mib; // Receiver committed, but the response timed out.
      throw new DOMException('timed out', 'TimeoutError');
    }
    if (chunks.length === 2) throw new TypeError('disconnected before commit');
    committed += init.body.size;
    return { ...info, ok: true, received: committed };
  });
  assert.deepEqual(await uploadInChunks(node, large, new AbortController().signal, n => progress.push(n / mib)), saved);
  assert.deepEqual(chunks, [[0, 8], [8, 2], [8, 1], [9, 1], [10, 1]]);
  assert.deepEqual(progress, [0, 8, 8, 9, 10, 11]);
  assert.deepEqual(calls, ['init', 'chunk', 'status', 'chunk', 'status', 'chunk', 'chunk', 'chunk', 'finish']);
});

test('a status response cannot increase a smaller init chunk limit', async t => {
  const sizes = [];
  mock(t, (action, init) => {
    if (action === 'init') return session;
    if (action === 'status') return { ...session, chunk_size: 4, ok: true, busy: false, received: 0 };
    if (action === 'finish') return receipt;
    sizes.push(init.body.size);
    if (sizes.length === 1) return new Response(null, { status: 408 });
    const offset = Number(init.headers.get('X-HyperADE-Drop-Offset'));
    return { ...session, ok: true, received: offset + init.body.size };
  });
  await uploadInChunks(node, file, new AbortController().signal, () => {});
  assert.deepEqual(sizes, [2, 2, 2, 2]);
});

test('900 KiB on the 1 MiB floor completes after 40s within the 90s chunk deadline', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const timer = t.mock.method(globalThis, 'setTimeout');
  const slow = new File([new Uint8Array(900 * 1024)], 'slow.bin');
  const info = { ...session, name: slow.name, size: slow.size, chunk_size: 2 ** 20 };
  const saved = { ...receipt, name: slow.name, size: slow.size };
  let start, finish;
  const started = new Promise(resolve => { start = resolve; });
  const finished = new Promise(resolve => { finish = resolve; });
  const calls = mock(t, async (action, init) => {
    if (action === 'init') return info;
    if (action === 'finish') return saved;
    assert.equal(action, 'chunk');
    start(init.signal);
    await finished;
    init.signal.throwIfAborted();
    return { ...info, ok: true, received: slow.size };
  });
  const upload = uploadInChunks(node, slow, new AbortController().signal, () => {});
  const signal = await started;
  assert.equal(timer.mock.calls[0].arguments[1], 90_000);
  t.mock.timers.tick(40_000);
  assert.equal(signal.aborted, false);
  finish();
  assert.deepEqual(await upload, saved);
  assert.deepEqual(calls, ['init', 'chunk', 'finish']);
  t.mock.timers.tick(90_000); // Completed requests must not leave a deadline behind.
  assert.equal(signal.aborted, false);
});
