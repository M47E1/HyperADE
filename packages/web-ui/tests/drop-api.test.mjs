import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, i18n, moduleUrl, routeApiUrl } from './load.mjs';

const { uploadInChunks, DropInterrupted, DROP_CANCEL } = await import(routeApiUrl);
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
  const queue = await import(await moduleUrl('drop.ts', {
    './api': apiUrl, './routeApi': routeApiUrl,
    './state': 'data:text/javascript,export const getState=()=>({epoch:0}),beginWrite=()=>()=>{},subscribeState=()=>{};',
  }));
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
