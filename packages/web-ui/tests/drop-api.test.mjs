import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, moduleUrl } from './load.mjs';

const { uploadInChunks, DropInterrupted, DROP_CANCEL } = await import(await moduleUrl('dropApi.ts', { './api': apiUrl }));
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
