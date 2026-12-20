import en from './en';

export type Language = 'en' | 'zh-CN';
export type Locale = 'auto' | Language;

const scopes = {
  // The English navigation and approval controls must survive a failed chunk.
  core: { en: () => ({ default: en }), 'zh-CN': () => import('./zh-CN') },
  shell: { en: () => import('./shell/en'), 'zh-CN': () => import('./shell/zh-CN') },
  board: { en: () => import('./board/en'), 'zh-CN': () => import('./board/zh-CN') },
  mesh: { en: () => import('./mesh/en'), 'zh-CN': () => import('./mesh/zh-CN') },
  shared: { en: () => import('./shared/en'), 'zh-CN': () => import('./shared/zh-CN') },
  commander: { en: () => import('./commander/en'), 'zh-CN': () => import('./commander/zh-CN') },
  drop: { en: () => import('./drop/en'), 'zh-CN': () => import('./drop/zh-CN') },
  room: { en: () => import('./room/en'), 'zh-CN': () => import('./room/zh-CN') },
  settings: { en: () => import('./settings/en'), 'zh-CN': () => import('./settings/zh-CN') },
  modals: { en: () => import('./modals/en'), 'zh-CN': () => import('./modals/zh-CN') },
};
type Scope = keyof typeof scopes;
export type Key = { [S in Scope]: keyof Awaited<ReturnType<typeof scopes[S]['en']>>['default'] }[Scope];
const loaded = new Set<Scope>(['core', 'shell']);
const failed = { en: new Set<Scope>(), 'zh-CN': new Set<Scope>() };
const messages: Record<Language, Partial<Record<Key, string>>> = { en: { ...en }, 'zh-CN': {} };
export let language: Language = 'en';
let requested: Language = 'en';

export function resolveLocale(locale: Locale, browser = globalThis.navigator?.language) {
  return locale === 'auto' ? (/^zh/i.test(browser ?? '') ? 'zh-CN' : 'en') : locale;
}

async function load(scope: Scope, lang: Language) {
  try {
    Object.assign(messages[lang], (await scopes[scope][lang]()).default);
    failed[lang].delete(scope);
  } catch {
    failed[lang].add(scope);
    if (lang !== 'en') await load(scope, 'en');
  }
}

export function translationFailed(scope: Scope) {
  const errors = failed[language];
  return errors.has('core') || errors.has('shell') || errors.has('shared') || errors.has(scope);
}

export async function withScope<T>(scope: Scope, view: Promise<T>) {
  const standalone = scope === 'board' || scope === 'mesh' || scope === 'shared';
  const needed: Scope[] = standalone ? [scope] : ['shared', scope];
  const strings = needed.map(name => {
    loaded.add(name);
    return load(name, requested);
  });
  // Gate forms and dialogs alongside their view, independently of locale fallback and route-specific CSS.
  const controls = !standalone && typeof document !== 'undefined' && import('../formControls.css');
  const [result] = await Promise.all([view, controls, ...strings]);
  return result;
}

export async function setLocale(locale: Locale) {
  const next = requested = resolveLocale(locale);
  await Promise.all(Array.from(loaded, scope => load(scope, next)));
  if (requested === next) language = next;
  return language;
}

export const lookup = (key: Key) => messages[language][key] ?? messages.en[key];

export function t(key: Key, values?: Record<string, string | number>) {
  const text = lookup(key);
  if (!text) return [key, ...Object.values(values ?? {})].join(': ');
  return values ? text.replace(/\{(\w+)\}/g, (_, name) => String(values[name])) : text;
}
