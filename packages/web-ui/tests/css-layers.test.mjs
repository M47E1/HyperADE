import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import test from 'node:test';
import postcss from 'postcss';

const src = new URL('../src/', import.meta.url);
const layers = ['reset', 'tokens', 'base', 'components', 'views'];
const order = '@layer ' + layers.join(', ') + ';';

function check(css, file = 'sample.css') {
  const root = postcss.parse(css, { from: file });
  const first = file === 'style.css' && root.nodes.find(n => n.type !== 'comment');
  if (file === 'style.css') assert.equal(first && css.slice(first.source.start.offset, first.source.end.offset), order, 'layer order');
  const boundaries = new Set();
  root.walk(n => {
    if (n === first || n.type === 'comment') return;
    const { start, end } = n.source;
    const name = n.type === 'atrule' && n.name.toLowerCase();
    if (name === 'import') {
      const layer = n.params.match(/^(?:"[^"]*"|'[^']*'|url\([^)]*\))\s+layer\(\s*(\w+)\s*\)/i);
      assert.ok(n.parent === root && !n.nodes && layers.includes(layer?.[1]), file + ': unknown import layer');
    } else if (name === 'layer') {
      assert.ok(n.parent === root && n.nodes && layers.includes(n.params), file + ': unknown layer ' + n.params);
    } else assert.ok(n.parent !== root, file + ': unlayered ' + start.line);
    if (n.nodes) {
      assert.ok(start.line !== end.line && !boundaries.has(start.line), file + ': packed blocks at ' + start.line);
      boundaries.add(start.line);
      boundaries.add(end.line);
    }
    if (n.type !== 'decl') return;
    if (/^border-(left|inline-start)(-width)?$/i.test(n.prop))
      assert.match(n.value, /^(?:none|0(?:\.0+)?[a-z]*)(?:\s|$)/i, file + ': left accent at ' + start.line);
    if (/^border(?:-style)?$/i.test(n.prop) && /\.unit-surface\b/.test(n.parent.selector))
      assert.doesNotMatch(n.value, /\bdashed\b/i, file + ': dashed unit surface');
  });
  root.walkComments(n => { n.remove(); });
  root.toString().split(/\r?\n/).forEach((line, i) => {
    assert.ok(line.length <= 180, file + ': long line ' + (i + 1));
  });
}

test('all Web UI styles use the shell layer order and readable blocks', async () => {
  const files = await readdir(src, { recursive: true });
  assert.ok(files.includes('style.css'));
  for (const file of files.filter(f => f.endsWith('.css'))) {
    check(await readFile(new URL(file, src), 'utf8'), file);
  }
});

test('action surfaces outrank the transparent reset without clipping the unit artwork', async () => {
  const styles = postcss.parse(await readFile(new URL('style.css', src), 'utf8'));
  const controls = postcss.parse(await readFile(new URL('controls.css', src), 'utf8'));
  const reset = styles.nodes.find(n => n.params === 'reset');
  assert.ok(reset.nodes.some(n => n.selector === ':where(button)' && n.nodes.some(d => d.prop === 'background' && d.value === 'transparent')));
  const components = controls.nodes.find(n => n.params === 'components');
  const actions = components.nodes.find(n => n.selector?.includes('form.approval button'));
  for (const target of ['.panel', 'dialog', '.onboarding-banner', '.add-menu-wrap button', '.btn-primary', '.btn-ghost', '.btn-danger']) {
    assert.ok(actions.selector.includes(target), target);
  }
  const props = Object.fromEntries(actions.nodes.map(d => [d.prop, d.value]));
  assert.equal(props.background, 'var(--btn-bg)');
  assert.equal(props.border, '1px solid var(--btn-border)');
  assert.equal(props.color, 'var(--ink)');
  assert.equal(props['white-space'], 'nowrap');
  const views = styles.nodes.find(n => n.params === 'views');
  const surface = views.nodes.find(n => n.selector === '.unit-surface');
  assert.match(surface.nodes.find(d => d.prop === 'clip-path').value, /^var\(--chamfer-/);
  styles.walkRules('.unit', n => assert.ok(!n.nodes.some(d => d.prop === 'clip-path')));
});

test('comments and strings cannot fake layers or rule boundaries', () => {
  const sample = '/* ' + order.repeat(5) + ' */\n' + order + '\n' +
    '@layer views {\n  @media (hover:hover) {\n    a::after {\n      content: "} a { /*";\n    }\n  }\n}';
  check(sample, 'style.css');
  check('@import "base.css" layer(base);\n@layer views {\n  @keyframes spin {\n    to {\n      rotate: 1turn;\n    }\n  }\n}');
  assert.throws(() => check(sample.replace('\n' + order, ''), 'style.css'), /layer order/);
  assert.throws(() => check('/* @layer views { */ a { color: red } /* } */'), /unlayered/);
  assert.throws(() => check('@media print {\n}'), /unlayered/);
  assert.throws(() => check('@layer other {\n}'), /unknown layer/);
  for (const suffix of ['', ' layer', ' layer(other)'])
    assert.throws(() => check('@import "other.css"' + suffix + ';'), /unknown import layer/);
  assert.throws(() => check('@layer base {\n  @LAYER other {\n  }\n}'), /unknown layer/);
});

test('reject compressed rules, long declarations and leading accent bars', () => {
  const wrap = body => '@layer components {\n' + body + '\n}';
  assert.throws(() => check(wrap('a{color:red}b{color:blue}')), /packed/);
  assert.throws(() => check(wrap('a {\n} b {\n}')), /packed/);
  assert.throws(() => check(wrap('a {\n  --label: ' + 'a'.repeat(180) + ';\n}')), /long line/);
  assert.throws(() => check(wrap('.unit>.unit-surface {\n  border: 1px dashed red;\n}')), /dashed unit surface/);
  for (const bar of ['border-left: 2px solid red', 'border-inline-start: solid .25rem var(--ink)']) {
    assert.throws(() => check(wrap('a {\n  ' + bar + ';\n}')), /left accent/);
  }
});
