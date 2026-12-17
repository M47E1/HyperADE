import { readFile } from 'node:fs/promises';
import ts from 'typescript';

const defaultImports = {};

export async function moduleUrl(name, imports = {}, project = source => source) {
  const source = await readFile(new URL(`../src/${name}`, import.meta.url), 'utf8');
  let { outputText } = ts.transpileModule(project(source), { fileName: name, compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX, jsxImportSource: 'preact',
  } });
  for (const [from, to] of Object.entries({ ...defaultImports, ...imports })) {
    const url = JSON.stringify(to);
    outputText = outputText.replace(`from '${from}'`, `from ${url}`).replace(`from "${from}"`, `from ${url}`)
      .replace(`import('${from}')`, `import(${url})`).replace(`import("${from}")`, `import(${url})`);
  }
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`;
}

export const enUrl = await moduleUrl('i18n/en.ts');
export const zhCNUrl = await moduleUrl('i18n/zh-CN.ts');
export const i18nUrl = await moduleUrl('i18n/index.ts', {
  './en': enUrl, './zh-CN': zhCNUrl, 'preact/compat': import.meta.resolve('preact/compat'),
});
defaultImports['./i18n'] = i18nUrl;
defaultImports['../i18n'] = i18nUrl;
export const typesUrl = await moduleUrl('types.ts');
export const fleetSeatsUrl = await moduleUrl('fleetSeats.ts', { './types': typesUrl });
defaultImports['./fleetSeats'] = fleetSeatsUrl;
const protocolUrl = await moduleUrl('../../protocol/ts/index.ts');
export const apiUrl = await moduleUrl('api.ts', { './types': typesUrl, '../../protocol/ts/index': protocolUrl });

export const scopeUrls = {};
for (const scope of ['commander', 'drop', 'settings', 'modals']) {
  const english = await moduleUrl(`i18n/scopes/${scope}.en.ts`);
  const chinese = await moduleUrl(`i18n/scopes/${scope}.zh-CN.ts`);
  // These fixtures invoke component functions directly, outside Preact. The
  // translator stays real; hook subscriptions are exercised in i18n.test.mjs.
  const url = await moduleUrl(`i18n/${scope}.ts`, {
    './index': i18nUrl, [`./scopes/${scope}.en`]: english, [`./scopes/${scope}.zh-CN`]: chinese,
  }, source => source.replace('export const { t, rich, useScope }', 'export const { t, rich }') +
    '\nexport const useScope = () => {};');
  scopeUrls[scope] = { english, chinese, url };
  defaultImports[`./i18n/${scope}`] = url;
  defaultImports[`../i18n/${scope}`] = url;
}
