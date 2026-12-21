import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import test from 'node:test';
import postcss from 'postcss';

const srcDir = new URL('../src/', import.meta.url);
const readCss = async file => postcss.parse(await readFile(new URL(file, srcDir), 'utf8'), { from: file });

function ruleProps(root, selector) {
  const out = {};
  root.walkRules(rule => {
    if (rule.selectors.includes(selector)) {
      rule.walkDecls(d => { out[d.prop] = d.value.trim(); });
    }
  });
  return out;
}

test('v1.3 Project Edge defines chamfer and micro-bevel craft tokens across all three themes', async () => {
  const style = await readCss('style.css');
  const controls = await readCss('controls.css');
  const rootTokens = { ...ruleProps(style, ':root'), ...ruleProps(controls, ':root') };

  for (const cut of ['--chamfer-4', '--chamfer-6', '--chamfer-8', '--chamfer-12']) {
    assert.match(rootTokens[cut], /^polygon\(/, cut);
  }
  for (const [cut, px] of [['--chamfer-top-4', '4px'], ['--chamfer-top-6', '6px'], ['--chamfer-top-8', '8px']]) {
    assert.equal(
      rootTokens[cut],
      `polygon(${px} 0,100% 0,100% calc(100% - ${px}),calc(100% - ${px}) 100%,0 100%,0 ${px})`,
      cut,
    );
  }
  for (const theme of [':root', ':root[data-theme=light]', ':root[data-theme=geek]']) {
    const tokens = { ...ruleProps(style, ':root'), ...ruleProps(style, theme) };
    assert.match(tokens['--bevel-edge'], /^linear-gradient\(165deg,/, theme + ' --bevel-edge');
    assert.match(tokens['--surface-grad'], /^linear-gradient\(180deg,/, theme + ' --surface-grad');
    assert.ok(tokens['--well-bg'], theme + ' --well-bg');
    assert.match(tokens['--well-lip'], /inset\s+0\s+1px/, theme + ' --well-lip');
    assert.match(tokens['--chamfer-shadow'], /^drop-shadow\(/, theme + ' --chamfer-shadow');
  }

  let bevelTargets = [];
  controls.walkRules(rule => {
    if (!rule.selector.includes('::before')) return;
    const p = Object.fromEntries(rule.nodes.filter(n => n.type === 'decl').map(d => [d.prop, d.value.trim()]));
    if (p.background === 'var(--bevel-edge)' && p['mask-composite'] === 'exclude' && p['clip-path'] === 'inherit') {
      assert.equal(p['pointer-events'], 'none', 'bevel ring must not capture pointer events');
      assert.equal(p.padding, '1px', 'bevel ring must be 1px');
      bevelTargets.push(rule.selector);
    }
  });
  const combined = bevelTargets.join(',');
  for (const target of ['.panel', 'dialog', '.modal', '.unit-surface', '.relay .module', '.primary', '.compute-stage', '.cloud-stage']) {
    assert.ok(combined.includes(target), 'missing closed 1px bevel ring target: ' + target);
  }
});

test('v1.3 three-zone geometry separates chamfered main/modal UI, rounded settings, and circular primitives', async () => {
  const [style, controls, forms, ops, onboarding, update, room, pair, colab, inbox, palette, diff, updateModal, addHub] =
    await Promise.all([
      'style.css', 'controls.css', 'formControls.css', 'ops.css', 'views/onboarding.css',
      'views/update.css', 'views/room.css', 'views/pair.css', 'views/colab.css',
      'views/decisionInbox.css', 'views/commandPalette.css', 'views/diff.css', 'views/updateModal.css',
      'views/addHubModal.css',
    ].map(readCss));

  // Zone 1: Main UI + Modals use chamfer geometry and zero outer radius
  const rootCtrl = ruleProps(controls, ':root');
  assert.equal(rootCtrl['--panel-radius'], '0px');
  assert.equal(rootCtrl['--dialog-radius'], '0px');
  assert.equal(rootCtrl['--btn-radius'], '0px');
  assert.equal(rootCtrl['--panel-clip'], 'var(--chamfer-12)');
  assert.equal(rootCtrl['--card-clip'], 'var(--chamfer-8)');
  assert.equal(rootCtrl['--btn-clip'], 'var(--chamfer-6)');

  for (const sel of ['dialog', '.modal']) {
    const p = ruleProps(forms, sel);
    assert.equal(p['border-radius'], 'var(--dialog-radius)', sel);
    assert.equal(p['clip-path'], 'var(--chamfer-12)', sel);
  }
  assert.equal(ruleProps(controls, '.panel')['clip-path'], 'var(--panel-clip)');
  assert.equal(ruleProps(controls, '.notice')['clip-path'], 'var(--card-clip)');
  assert.equal(ruleProps(ops, 'button.war-mini-btn')['clip-path'], 'var(--chamfer-6)');
  assert.equal(ruleProps(palette, '.command-palette [role=option]')['clip-path'], 'var(--chamfer-6)');
  assert.equal(ruleProps(inbox, '.inbox-card')['clip-path'], 'var(--chamfer-8)');
  assert.equal(ruleProps(pair, '.pair-tabs')['clip-path'], 'var(--chamfer-8)');
  assert.equal(ruleProps(colab, '.ephem-tabs')['clip-path'], 'var(--chamfer-8)');
  assert.equal(ruleProps(updateModal, '.update-tile')['clip-path'], 'var(--chamfer-8)');
  assert.equal(ruleProps(room, '.room-message')['clip-path'], 'var(--chamfer-8)');
  assert.equal(ruleProps(diff, '.diff-review button')['clip-path'], 'var(--chamfer-6)');
  assert.equal(ruleProps(addHub, '.add-hub-card')['clip-path'], 'var(--chamfer-8)');
  assert.equal(ruleProps(style, '.top-right button:not(.theme-dot)')['clip-path'], 'var(--chamfer-top-6)');
  assert.equal(ruleProps(style, '.top nav .nav-count')['clip-path'], 'var(--chamfer-top-4)');
  assert.equal(ruleProps(style, '.window-controls button')['clip-path'], 'none');
  assert.equal(ruleProps(style, '.window-controls button')['border-radius'], '0');

  // Text inputs keep crisp micro-radius without chamfer cursor clipping
  const formInput = ruleProps(forms, ':where(dialog,.panel,.theme-page) :where(input:not([type=checkbox],[type=radio]),textarea,select)');
  assert.equal(formInput['border-radius'], 'var(--ctrl-radius)');
  assert.equal(formInput['clip-path'], 'none');

  // Zone 2: #settings (.theme-page) stays micro-rounded and unclipped, while dialogs restore chamfers
  const settings = ruleProps(controls, '.theme-page');
  assert.equal(settings['--panel-radius'], '8px');
  assert.equal(settings['--ctrl-radius'], '6px');
  assert.equal(settings['--btn-clip'], 'none');
  assert.equal(settings['--panel-clip'], 'none');
  assert.equal(settings['--card-clip'], 'none');
  assert.equal(settings['--bevel-on'], 'none');
  const geekSettings = ruleProps(controls, ':root[data-theme=geek] .theme-page');
  assert.equal(geekSettings['--panel-radius'], '6px');
  assert.equal(geekSettings['--ctrl-radius'], '4px');
  assert.equal(ruleProps(forms, 'dialog')['--bevel-on'], 'block');

  // v8.0 skewed parallelogram theme swatches
  const themeDot = ruleProps(style, '.theme-dot');
  assert.equal(themeDot['border-radius'], '3px', '.theme-dot');
  assert.equal(themeDot.transform, 'skewX(-14deg)', '.theme-dot');
  assert.equal(themeDot['clip-path'], 'none', '.theme-dot');
  assert.equal(ruleProps(style, '.theme-dot svg').transform, 'skewX(14deg)', '.theme-dot svg');

  // Zone 3: Circular optical / rotational primitives retain 50% radius and no chamfer clip
  for (const [css, sel] of [
    [style, '.relay .orb'],
    [forms, '.dot'],
    [update, '.update-dot'],
    [onboarding, '.onboarding-step span'],
    [ops, '.cmd-isolate input::before'],
  ]) {
    const p = ruleProps(css, sel);
    assert.equal(p['border-radius'], '50%', sel);
    assert.doesNotMatch(p['clip-path'] ?? 'none', /chamfer/, sel);
  }
});

test('v1.3 CSS has zero Left Accent Borders and respects GPU 60fps drop-shadow guardrails', async () => {
  const files = (await readdir(srcDir, { recursive: true })).filter(f => f.endsWith('.css'));
  const hotRowRe = /(?:\.msg\b|\.msg-ava-pop|\.turn\b|\.cmd-turns\b|\.log-row\b|\.room-message\b)/;
  const microTagRe = /(?:\.chip\b|\.badge\b|\.f-tag\b|\.cmd-proj-tag\b|\.cmd-staged-chip\b|\.session-tag\b|\.file-tag\b)/;

  for (const file of files) {
    const root = await readCss(file);
    root.walkRules(rule => {
      rule.walkDecls(d => {
        if (/^border-(?:left|inline-start)(?:-width)?$/i.test(d.prop)) {
          assert.match(d.value, /^(?:none|0(?:\.0+)?[a-z]*)(?:\s|$)/i, `${file}: left accent on ${rule.selector}`);
        }
        if (d.prop === 'filter' && /drop-shadow\(|--chamfer-shadow/.test(d.value)) {
          assert.doesNotMatch(rule.selector, hotRowRe, `${file}: forbidden drop-shadow on scrolling row ${rule.selector}`);
          assert.doesNotMatch(rule.selector, microTagRe, `${file}: forbidden drop-shadow on micro-tag ${rule.selector}`);
        }
      });
    });
  }
});
