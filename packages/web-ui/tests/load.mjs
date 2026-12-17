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

export const typesUrl = await moduleUrl('types.ts');
export const fleetSeatsUrl = await moduleUrl('fleetSeats.ts', { './types': typesUrl });
defaultImports['./fleetSeats'] = fleetSeatsUrl;
export const apiUrl = await moduleUrl('api.ts', { './types': typesUrl });
export const enUrl = await moduleUrl('i18n/en.ts');
export const zhCNUrl = await moduleUrl('i18n/zh-CN.ts');
export const i18nUrl = await moduleUrl('i18n/index.ts', {
  './en': enUrl, './zh-CN': zhCNUrl, 'preact/compat': import.meta.resolve('preact/compat'),
});
defaultImports['./i18n'] = i18nUrl;
