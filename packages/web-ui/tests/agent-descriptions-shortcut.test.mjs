import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import ts from 'typescript';
import { i18n, moduleUrl } from './load.mjs';

const dataModule = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const jsx = import.meta.resolve('preact/jsx-runtime');
const descriptionUrl = await moduleUrl('agentDescription.ts');
const { agentDescription, defaultAgentDescription, describedAdapters } = await import(descriptionUrl);

test('Agent descriptions prefer node > adapter > built-in role > features > node name', () => {
  const features = ['模型', '审批', '附件'];
  const resolve = (overrides, adapter = 'codex', caps = features) => agentDescription(overrides, 'peer', adapter, caps, 'Peer');
  assert.equal(resolve({ codex: '通用', 'peer:codex': '远端' }), '远端');
  assert.equal(resolve({ codex: '通用', 'peer:codex': '' }), '通用');
  assert.equal(resolve({ 'other:codex': '其他', codex: '' }), defaultAgentDescription('codex'));
  assert.equal(resolve(undefined, 'custom'), '模型 · 审批 · 附件');
  assert.equal(resolve({}, 'constructor', []), 'Peer');
  assert.deepEqual(describedAdapters, ['codex', 'agy-acp', 'claude-code', 'dsh', 'opencode', 'gemini-cli', 'kimi-code', 'qwen-code', 'pi-rpc']);
  assert.equal(resolve(undefined, 'gemini'), '模型 · 审批 · 附件');
  for (const id of describedAdapters) assert.equal(resolve(undefined, id), defaultAgentDescription(id));
});

test('Description editor renders fallback, saves one key live and clears that key', async t => {
  const fixture = {};
  globalThis.phase2DescriptionTest = fixture;
  t.after(() => { delete globalThis.phase2DescriptionTest; });
  const url = await moduleUrl('views/SetupPanel.tsx', {
    'preact/jsx-runtime': jsx,
    '../agentDescription': descriptionUrl,
  }, source => {
    const ast = ts.createSourceFile('SetupPanel.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    return `import { defaultAgentDescription } from '../agentDescription';
      import { t } from '../i18n';
      const f = globalThis.phase2DescriptionTest, Notice = () => {};
      const useState = value => [f.values.length ? f.values.shift() : value, () => {}];
      const mutateTheme = (epoch, write) => { f.epoch = epoch; return write(); };
      const writeTheme = patch => { f.calls.push(patch); return Promise.resolve(patch); };
      export ${ast.statements.find(node => node.name?.text === 'DescriptionEditor').getText(ast)}`;
  });
  const { DescriptionEditor } = await import(url);
  const props = { ready: true, epoch: 7, target: 'peer:codex', descriptions: { codex: '通用', 'peer:codex': '已保存' } };
  fixture.values = ['新的描述']; fixture.calls = [];
  const [form] = DescriptionEditor(props).props.children;
  assert.equal(form.props.children[0].props.children[1].props.placeholder, '通用');
  assert.equal(form.props.children[0].props.children[1].props.value, '新的描述');
  form.props.onSubmit({ preventDefault() {} });
  assert.equal(fixture.epoch, 7);
  assert.deepEqual(fixture.calls, [{ agent_descriptions: { 'peer:codex': '新的描述' } }]);
  fixture.values = [];
  const [savedForm] = DescriptionEditor(props).props.children;
  savedForm.props.children[2].props.onClick();
  assert.deepEqual(fixture.calls.at(-1), { agent_descriptions: { 'peer:codex': '' } });
});

test('native shortcut sends only the fixed bridge message; browser exposes no action', async t => {
  const previous = globalThis.window;
  t.after(() => { globalThis.window = previous; });
  const icons = await moduleUrl('icons.tsx', { 'preact/jsx-runtime': jsx });
  globalThis.window = {};
  const source = await moduleUrl('native.tsx', { './icons': icons, 'preact/jsx-runtime': jsx });
  const browser = await import(source);
  assert.equal(browser.isNative(), false);
  assert.doesNotThrow(browser.createDesktopShortcut);
  const messages = [];
  globalThis.window = { chrome: { webview: { postMessage: msg => messages.push(msg) } } };
  const native = await import(source + '#native');
  assert.equal(native.isNative(), true);
  native.createDesktopShortcut();
  assert.deepEqual(messages, ['create_shortcut']);
  const theme = await readFile(new URL('../src/views/ThemeView.tsx', import.meta.url), 'utf8');
  assert.match(theme, /t\('phone'\)[\s\S]+isNative\(\) && <DesktopPreferences\/>/);
  assert.equal(i18n.t('phone'), '手机扫码接入');
  const prefs = await readFile(new URL('../src/views/DesktopPreferences.tsx', import.meta.url), 'utf8');
  for (const action of ['get_shell_prefs', 'set_shortcut:on', 'set_shortcut:off', 'set_autostart:on', 'set_autostart:off',
    'set_close_action:tray', 'set_close_action:exit']) assert.ok(prefs.includes("'" + action + "'"));
  const onboarding = await readFile(new URL('../src/views/OnboardingModal.tsx', import.meta.url), 'utf8');
  assert.match(onboarding, /hyperade:shell-prefs[\s\S]+hyperade:shortcut[\s\S]+post\('get_shell_prefs'\)/);
  assert.match(onboarding, /set_shortcut:on[\s\S]+set_shortcut:off/);
  assert.match(onboarding, /<Notice error=\{!shortcutNotice\.ok\}>\{shortcutNotice\.message\}/);
});

test('inline description saves only the node override and Escape cancels a subsequent blur', async t => {
  const fixture = { writes: [], epoch: 0, closes: 0, draft: '新的描述' };
  globalThis.inlineDescTest = fixture;
  t.after(() => { delete globalThis.inlineDescTest; });
  const { default: Editor } = await import(await moduleUrl('views/InlineDescription.tsx', {
    'preact/jsx-runtime': jsx,
    'preact/hooks': dataModule(`const t = globalThis.inlineDescTest;
      export const useRef = v => ({current:v}), useEffect = () => {};
      export const useState = v => [typeof v === 'function' ? t.draft : v, () => {}];`),
    '../state': dataModule(`const t = globalThis.inlineDescTest;
      export const getState = () => ({epoch: 7, theme: {agent_descriptions: {'local:codex': '已保存'}}});
      export const useStore = select => select(getState());
      export const mutateTheme = (epoch, op) => { t.epoch = epoch; return op(); };`),
    '../api': dataModule(`export const errorText = error => error.message;
      export const writeTheme = patch => { globalThis.inlineDescTest.writes.push(patch); };`),
  }));
  const props = { descKey: 'local:codex', fallback: '通用', close: () => fixture.closes++ };
  const input = Editor(props).props.children[0];
  input.props.onKeyDown({ key: 'Enter', preventDefault() {} });
  input.props.onBlur();
  await Promise.resolve();
  assert.equal(fixture.epoch, 7);
  assert.deepEqual(fixture.writes, [{ agent_descriptions: { 'local:codex': '新的描述' } }]);
  const cancelled = Editor(props).props.children[0];
  cancelled.props.onKeyDown({ key: 'Escape', preventDefault() {} });
  cancelled.props.onBlur();
  assert.equal(fixture.writes.length, 1);
  assert.equal(fixture.closes, 2);
});
