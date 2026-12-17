import type { ComponentChildren } from 'preact';
import { useSyncExternalStore } from 'preact/compat';
import type { LocalePref, ResolvedLocale } from '../types';
import en from './en';

type Dict = Record<string, string>;
type ExtractVars<S extends string> = S extends `${string}{${infer Name}}${infer Rest}` ? Name | ExtractVars<Rest> : never;
type Args<S extends string, V> = [ExtractVars<S>] extends [never] ? [] : [Record<ExtractVars<S>, V>];

let activeLocale: ResolvedLocale = 'en';
let loadSeq = 0;
const listeners = new Set<() => void>();
const scopes = new Map<() => Promise<unknown>, () => void>();

export function createScope<D extends Dict>(english: D, loadZh: () => Promise<Record<keyof D, string>>, route = true) {
  let chinese: Record<keyof D, string> | undefined;
  let pending: Promise<unknown> | undefined;
  const load = () => {
    if (pending) return pending;
    const request = loadZh().then(dict => {
      if (pending !== request) return;
      chinese = dict;
      if (activeLocale === 'zh-CN') listeners.forEach(listener => listener());
    }).catch(error => {
      if (pending === request) pending = undefined;
      throw error;
    });
    return pending = request;
  };
  const reset = () => { chinese = undefined; pending = undefined; };
  if (route) scopes.set(load, reset);
  const snapshot = () => activeLocale === 'zh-CN' && chinese !== undefined;
  if (activeLocale === 'zh-CN') void load().catch(() => {});

  function message(key: keyof D) {
    return (activeLocale === 'zh-CN' ? chinese?.[key] : undefined) ?? english[key] ?? String(key);
  }
  function translate<K extends keyof D>(key: K, ...args: Args<D[K], string | number>): string {
    const vars: Record<string, string | number> | undefined = args[0];
    return vars ? message(key).replace(/\{(\w+)\}/g, (token, name: string) =>
      Object.hasOwn(vars, name) ? String(vars[name]) : token) : message(key);
  }
  function rich<K extends keyof D>(key: K, ...args: Args<D[K], ComponentChildren>): ComponentChildren {
    const vars: Record<string, ComponentChildren> | undefined = args[0];
    return vars ? message(key).split(/\{(\w+)\}/g).map((part, i) =>
      i % 2 === 0 ? part : Object.hasOwn(vars, part) ? vars[part] : '{' + part + '}') : message(key);
  }
  function useScope() {
    if (activeLocale === 'zh-CN' && !pending) void load().catch(() => {});
    return useSyncExternalStore(subscribe, snapshot);
  }
  return { t: translate, rich, useScope, load, reset };
}

const core = createScope(en, () => import('./zh-CN').then(module => module.zhCN), false);

export function resolveLocale(pref: LocalePref, navLang?: string): ResolvedLocale {
  if (pref === 'en' || pref === 'zh-CN') return pref;
  const language = navLang ?? (typeof navigator !== 'undefined' ? navigator.language : '');
  return language.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en';
}

export const t = core.t;
export const rich = core.rich;

export async function setLocale(pref: LocalePref): Promise<ResolvedLocale> {
  const seq = ++loadSeq;
  const next = resolveLocale(pref);
  if (next === 'zh-CN') await core.load();
  if (seq !== loadSeq) return activeLocale;
  const changed = activeLocale !== next;
  activeLocale = next;
  if (typeof document !== 'undefined') document.documentElement.lang = next;
  if (next === 'zh-CN') void Promise.allSettled(Array.from(scopes.keys(), load => load()));
  if (changed) listeners.forEach(listener => listener());
  return activeLocale;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
const getSnapshot = () => activeLocale;
const getServerSnapshot = (): ResolvedLocale => 'en';
// Preact's compat typings expose only the first two parameters.
const useLocaleStore: (subscribe: (onStoreChange: () => void) => () => void, snapshot: typeof getSnapshot,
  serverSnapshot: typeof getServerSnapshot) => ResolvedLocale = useSyncExternalStore;

export function useLocale(): ResolvedLocale {
  return useLocaleStore(subscribe, getSnapshot, getServerSnapshot);
}

const relativeFormats = new Map<ResolvedLocale, Intl.RelativeTimeFormat | null>();
const clockFormats = new Map<ResolvedLocale, Intl.DateTimeFormat | null>();

function cachedFormat<T>(cache: Map<ResolvedLocale, T | null>, locale: ResolvedLocale, create: () => T | null) {
  if (!cache.has(locale)) {
    try { cache.set(locale, create()); }
    catch { cache.set(locale, null); }
  }
  return cache.get(locale);
}

export function formatRelativeTime(iso: string | null | undefined, locale: ResolvedLocale): string {
  const seconds = (Date.parse(iso ?? '') - Date.now()) / 1000;
  if (!Number.isFinite(seconds)) return '—';
  const abs = Math.abs(seconds);
  const [unit, size] = abs >= 86400 ? ['day', 86400] as const : abs >= 3600 ? ['hour', 3600] as const
    : abs >= 60 ? ['minute', 60] as const : ['second', 1] as const;
  const value = Math.trunc(seconds / size) || 0;
  const format = cachedFormat(relativeFormats, locale, () => Intl.RelativeTimeFormat.supportedLocalesOf(locale).length
    ? new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }) : null);
  return format?.format(value, unit) ?? `${value > 0 ? '+' : ''}${value}${unit[0]}`;
}

export function formatClock(ts: number | string | Date | null | undefined, locale: ResolvedLocale): string {
  const date = new Date(typeof ts === 'string' ? Date.parse(ts) : ts instanceof Date ? ts.getTime() : ts ?? NaN);
  if (!Number.isFinite(date.getTime())) return '—';
  const format = cachedFormat(clockFormats, locale, () => Intl.DateTimeFormat.supportedLocalesOf(locale).length
    ? new Intl.DateTimeFormat(locale, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }) : null);
  return format?.format(date) ?? [date.getHours(), date.getMinutes()].map(value => String(value).padStart(2, '0')).join(':');
}

export function __resetI18nForTest() {
  ++loadSeq;
  activeLocale = 'en';
  listeners.clear();
  core.reset();
  scopes.forEach(reset => reset());
  relativeFormats.clear();
  clockFormats.clear();
  if (typeof document !== 'undefined') document.documentElement.lang = 'en';
}
