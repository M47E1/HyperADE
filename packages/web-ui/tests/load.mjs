import { readFile } from 'node:fs/promises';
import ts from 'typescript';

const defaultImports = {};
defaultImports['../../protocol/ts'] = defaultImports['../../../protocol/ts'] =
  new URL('../../protocol/ts/index.ts', import.meta.url).href;

export async function moduleUrl(name, imports = {}, project = source => source) {
  const source = await readFile(new URL(`../src/${name}`, import.meta.url), 'utf8');
  let { outputText } = ts.transpileModule(project(source), { fileName: name, compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX, jsxImportSource: 'preact',
  } });
  for (const [from, to] of Object.entries({ ...defaultImports, ...imports })) {
    outputText = outputText.replace(`from '${from}'`, `from ${JSON.stringify(to)}`).replace(`from "${from}"`, `from ${JSON.stringify(to)}`);
  }
  return `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`;
}

// Data-URL modules need absolute URLs for the runtime's static and dynamic imports.
export const localeUrl = (project = source => source) => moduleUrl('i18n/index.ts', {}, source => project(source).replace(/'(\.\/[^']+)'/g,
  (_, path) => JSON.stringify(new URL('../src/i18n/' + path + '.ts', import.meta.url).href)));
export const i18nUrl = await localeUrl();
defaultImports['./i18n'] = defaultImports['../i18n'] = i18nUrl;
export const i18n = await import(i18nUrl);
// Preserve the Chinese assertions in the original UI fixtures.
await i18n.setLocale('zh-CN');
for (const scope of ['board', 'mesh', 'commander', 'drop', 'settings', 'modals']) await i18n.withScope(scope, Promise.resolve());

const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
defaultImports['./PolicySelector'] = await moduleUrl('views/PolicySelector.tsx', jsx);
export const kitUrl = await moduleUrl('kit.tsx', {
  preact: import.meta.resolve('preact'), 'preact/hooks': import.meta.resolve('preact/hooks'),
  ...jsx,
});
defaultImports['./kit'] = defaultImports['../kit'] = kitUrl;
// Only dialog tests need the deferred icon exports.
export async function openIconsUrl() {
  return moduleUrl('openIcons.tsx', { ...jsx, './icons': await moduleUrl('icons.tsx', jsx) });
}
export const typesUrl = await moduleUrl('types.ts');
defaultImports['./onboarding'] = defaultImports['../onboarding'] = await moduleUrl('onboarding.ts');
export const fleetSeatsUrl = await moduleUrl('fleetSeats.ts', { './types': typesUrl });
defaultImports['./fleetSeats'] = fleetSeatsUrl;
defaultImports['./replyText'] = await moduleUrl('replyText.ts');
export const apiUrl = await moduleUrl('api.ts', { './types': typesUrl });
export const routeApiUrl = await moduleUrl('routeApi.ts', { './api': apiUrl });
defaultImports['../routeApi'] = routeApiUrl;
export const agentReadyUrl = await moduleUrl('agentReady.ts', {
  './extensionsApi': 'data:text/javascript,export const stageExtensionPrompt=()=>{};',
  './state': 'data:text/javascript,export const getState=()=>({epoch:0,nodes:[],mesh:undefined}),selectCommander=()=>{};',
  './types': typesUrl,
});
defaultImports['./agentReady'] = defaultImports['../agentReady'] = agentReadyUrl;
export const cooldownUrl = await moduleUrl('cooldown.ts');
defaultImports['./cooldown'] = defaultImports['../cooldown'] = cooldownUrl;
