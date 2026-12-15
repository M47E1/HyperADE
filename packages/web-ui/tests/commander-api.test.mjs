import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const source = await readFile(new URL('../src/api.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
});
const { readModels, createWorkspace, startTurn, uploadMedia, MAX_MEDIA_SIZE } =
  await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

function mockApi(t, reply) {
  const requests = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  t.after(() => {
    if (saved) Object.defineProperty(globalThis, 'location', saved);
    else delete globalThis.location;
  });
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push({ url, ...init });
    return Response.json(reply(url, init));
  });
  return requests;
}

test('attachment upload uses raw bytes and a single Unicode-safe encoding, preserving the suffix', async t => {
  const requests = mockApi(t, (_, { body }) => ({ media_id: 'upload-a', name: 'saved.png', size: body.size }));
  const signal = new AbortController().signal;
  const short = new File(['x'], '项目 100%.png');
  const long = new File(['abc'], `${'袋😀'.repeat(107)}.png`);
  for (const file of [short, long]) await uploadMedia('local', file, signal);
  const [a, b] = requests;
  const header = 'X-HyperADE-Media-Name';
  assert.equal(a.url, '/api/nodes/local/media');
  assert.equal(a.method, 'POST');
  assert.equal(a.headers.get('Content-Type'), 'application/octet-stream');
  assert.equal(a.headers.get(header), encodeURIComponent(short.name));
  assert.equal(b.body, long);
  assert.equal(b.signal, signal);
  const wireName = b.headers.get(header);
  assert.ok(wireName.length <= 1500);
  assert.ok(wireName.length > 1485);
  const name = decodeURIComponent(wireName);
  assert.ok(name.endsWith('.png'));
  assert.ok(long.name.startsWith(name.slice(0, -4)));
  await assert.rejects(uploadMedia('local', { size: MAX_MEDIA_SIZE + 1 }, signal), /25 MiB/);
  assert.equal(requests.length, 2);
});

test('Commander API sends the exact workspace, model and attached-turn contracts', async t => {
  const requests = mockApi(t, url => url.endsWith('/models') ? { models: [], default_model: 'sonnet' } : {});
  const target = { node: 'local', adapter: 'claude-code' };
  const workspace = { name: '截图', parent_id: 'root', git_init: true };
  const turn = { prompt: 'Review', workspace_id: 'created', model: 'sonnet', effort: 'high', media_ids: ['upload-a'], request_id: 'request-a' };
  assert.equal((await readModels(target)).default_model, 'sonnet');
  await createWorkspace(target, workspace);
  await createWorkspace(target, { name: 'default parent', git_init: false });
  await startTurn(target, turn);
  const path = '/api/nodes/local/agents/claude-code/';
  assert.deepEqual(requests.map(row => [row.url, row.method, row.body && JSON.parse(row.body)]), [
    [path + 'models', undefined, undefined],
    [path + 'workspaces', 'POST', workspace],
    [path + 'workspaces', 'POST', { name: 'default parent', git_init: false }],
    [path + 'turns', 'POST', turn],
  ]);
});
