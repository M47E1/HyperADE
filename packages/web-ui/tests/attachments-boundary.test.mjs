import assert from 'node:assert/strict';
import test from 'node:test';
import ts from 'typescript';
import { apiUrl, i18n, moduleUrl } from './load.mjs';

// Run the real handlers and upload loop without mounting the rest of Commander.
const { render } = await import(await moduleUrl('views/CommanderView.tsx', { '../api': apiUrl }, source => {
  const ast = ts.createSourceFile('CommanderView.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const parts = {};
  function visit(node) {
    const name = node.name?.text;
    if (ts.isVariableDeclaration(node) && ['sameSelection', 'thread', 'scope', 'attachments', 'isCurrent'].includes(name)) {
      parts[name] = node.parent.parent.getText();
    }
    if (ts.isFunctionDeclaration(node) && name === 'addFiles') parts.add = node.getText();
    if (ts.isJsxAttribute(node) && (['onPaste', 'onDrop'].includes(name) ||
        name === 'onClick' && node.getText().includes('setMedia('))) {
      parts[name] = node.initializer.expression.getText();
    }
    if (ts.isCallExpression(node) && node.expression.getText() === 'useEffect' && node.arguments[1]?.getText() === '[scope]') {
      parts.cleanup = node.arguments[0].body.statements.find(ts.isReturnStatement).expression.getText();
    }
    ts.forEachChild(node, visit);
  }
  visit(ast);
  return `
    import { MAX_MEDIA_COUNT, MAX_MEDIA_SIZE, uploadMedia } from '../routeApi';
    import { errorText } from '../api';
    import { t } from '../i18n';
    ${parts.sameSelection}
    export function render(state) {
      const { selection, epoch, primaryPaneId, media, batch, uploadBatchRef } = state;
      const target = selection, getState = () => state, getPrimaryPaneId = () => state.primaryPaneId;
      const mountedRef = { current: true }, ctxAbort = {}, ctxSeq = { current: 0 };
      const canAttach = true, busyForTarget = () => false;
      const setUploadScope = value => { state.uploading = value; };
      const setMediaError = value => { state.error = value; };
      const setMedia = update => { state.media = update(state.media); };
      const beginWrite = () => {
        let finish;
        state.done = new Promise(resolve => { finish = resolve; });
        return finish;
      };
      ${parts.thread} ${parts.scope} ${parts.attachments} ${parts.isCurrent}
      ${parts.add}
      return { paste: ${parts.onPaste}, drop: ${parts.onDrop}, remove: row => ${parts.onClick}, cleanup: ${parts.cleanup} };
    }`;
}));

const image = (name, size = 1) => ({ name, type: 'image/png', size });
function event(files, text = '') {
  return { clipboardData: { files, getData: () => text }, dataTransfer: { files },
    prevented: false, preventDefault() { this.prevented = true; } };
}

function fixture(ctx) {
  const state = { tab: 'commander', epoch: 1, primaryPaneId: 'first', batch: {}, uploadBatchRef: { current: 0 },
    selection: { node: 'local', adapter: 'codex', thread: 'a', workspace: 'repo' } };
  const old = globalThis.location;
  globalThis.location = { origin: 'http://localhost' };
  ctx.after(() => { globalThis.location = old; });
  const calls = [];
  ctx.mock.method(globalThis, 'fetch', async (_, { body, signal }) => {
    const id = calls.push({ body, signal });
    if (state.wait) await state.wait;
    return Response.json({ media_id: 'file-' + id, name: body.name, size: body.size });
  });
  return { state, calls };
}

test('paste filters by MIME, preserves accompanying text, and drop still accepts ordinary files', async ctx => {
  const { state, calls } = fixture(ctx);
  const text = { name: 'fake.png', type: 'text/plain', size: 1 };
  const plain = event([text, { ...text, type: '' }]);
  render(state).paste(plain);
  assert.equal(plain.prevented, false);
  assert.equal(calls.length, 0);
  const mixed = event([text, image('no-extension')], 'keep this');
  render(state).paste(mixed);
  await state.done;
  assert.equal(mixed.prevented, false);
  const only = event([image('photo.png')]);
  render(state).paste(only);
  await state.done;
  assert.equal(only.prevented, true);
  render(state).drop(event([text]));
  await state.done;
  assert.deepEqual(calls.map(c => c.body.name), ['no-extension', 'photo.png', 'fake.png']);
});

test('25 MiB and 8 are inclusive; an invalid batch uploads nothing and removal frees one slot', async ctx => {
  const { state, calls } = fixture(ctx);
  const limit = 25 * 1024 * 1024;
  render(state).drop(event([image('ok'), image('too-large', limit + 1)]));
  assert.equal(state.error, i18n.t('mediaSize'));
  assert.equal(calls.length, 0);
  render(state).drop(event(Array.from({ length: 8 }, (_, i) => image('item-' + i, i ? 1 : limit))));
  await state.done;
  assert.equal(state.media.rows.length, 8);
  render(state).paste(event([image('ninth')]));
  assert.equal(state.error, i18n.t('attachmentLimit'));
  assert.equal(calls.length, 8);
  render(state).remove(state.media.rows[0])();
  render(state).paste(event([image('replacement')]));
  await state.done;
  assert.equal(state.media.rows.length, 8);
  assert.equal(state.media.rows.at(-1).name, 'replacement');
});

for (const action of ['paste', 'drop']) {
  test(action + ': a switch during upload discards a late receipt and stops the old batch', async ctx => {
    const { state, calls } = fixture(ctx);
    let release;
    state.wait = new Promise(resolve => { release = resolve; });
    const old = render(state);
    old[action](event([image('late'), image('never')]));
    const pending = state.done;
    assert.equal(calls.length, 1);
    if (action === 'paste') {
      // Selection changes before effect cleanup. The receipt must already be stale.
      state.selection = { ...state.selection, thread: 'b' };
      release();
      await pending;
      assert.equal(calls.length, 1);
      assert.equal(state.media, undefined);
      render(state).paste(event([image('current')]));
    } else {
      state.primaryPaneId = 'another-session';
      old.cleanup();
      assert.equal(calls[0].signal.aborted, true);
      // The first fetch ignores abort and finishes while the new session is uploading.
      let finish;
      state.wait = new Promise(resolve => { finish = resolve; });
      render(state).drop(event([image('current')]));
      const active = state.batch.current;
      release();
      await pending;
      assert.equal(state.media, undefined);
      assert.equal(state.batch.current, active);
      assert.equal(state.uploading, active.scope);
      finish();
    }
    await state.done;
    assert.equal(state.error, '');
    assert.deepEqual(state.media.rows.map(row => row.name), ['current']);
    assert.equal(calls.length, 2);
  });
}
