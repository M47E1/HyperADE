import { useSyncExternalStore } from 'preact/compat';
import type { LocalePref, ResolvedLocale } from '../types';
import en, { type MessageKey } from './en';

type Dict = Record<MessageKey, string>;
type ExtractVars<S extends string> = S extends `${string}{${infer Name}}${infer Rest}` ? Name | ExtractVars<Rest> : never;
type Vars<K extends MessageKey> = ExtractVars<(typeof en)[K]>;

let activeDict: Dict = en;
let activeLocale: ResolvedLocale = 'en';
let zhPromise: Promise<Dict> | undefined;
let loadSeq = 0;
const listeners = new Set<() => void>();

export function resolveLocale(pref: LocalePref, navLang?: string): ResolvedLocale {
  if (pref === 'en' || pref === 'zh-CN') return pref;
  const language = navLang ?? (typeof navigator !== 'undefined' ? navigator.language : '');
  return language.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en';
}

export function t<K extends MessageKey>(key: K, ...args: [Vars<K>] extends [never] ? [] : [Record<Vars<K>, string | number>]): string {
  const message = activeDict[key] ?? en[key] ?? key;
  const vars: Partial<Record<string, string | number>> | undefined = args[0];
  return vars ? message.replace(/\{(\w+)\}/g, (token, name: string) => {
    const value = Object.hasOwn(vars, name) ? vars[name] : undefined;
    return value === undefined ? token : String(value);
  }) : message;
}

function loadChinese(): Promise<Dict> {
  if (zhPromise) return zhPromise;
  const pending = import('./zh-CN').then(module => module.zhCN).catch(error => {
    if (zhPromise === pending) zhPromise = undefined;
    throw error;
  });
  return zhPromise = pending;
}

export async function setLocale(pref: LocalePref): Promise<ResolvedLocale> {
  const seq = ++loadSeq;
  const next = resolveLocale(pref);
  const dict = next === 'zh-CN' ? await loadChinese() : en;
  if (seq !== loadSeq) return activeLocale;
  const changed = activeLocale !== next;
  activeDict = dict;
  activeLocale = next;
  if (typeof document !== 'undefined') document.documentElement.lang = next;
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
  zhPromise = undefined;
  activeDict = en;
  activeLocale = 'en';
  listeners.clear();
  relativeFormats.clear();
  clockFormats.clear();
  if (typeof document !== 'undefined') document.documentElement.lang = 'en';
}
