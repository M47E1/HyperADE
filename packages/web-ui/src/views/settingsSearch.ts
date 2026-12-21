import type { Language } from '../i18n';
import enSettings from '../i18n/settings/en';
import zhSettings from '../i18n/settings/zh-CN';
import type { SettingsSection } from '../types';

export interface SettingSearchEntry {
  readonly id: string;
  readonly section: SettingsSection;
  readonly targetId: string;
  readonly title: Readonly<Record<Language, string>>;
  readonly desc: Readonly<Record<Language, string>>;
  readonly keywords: readonly string[];
}

type SettingsDict = typeof enSettings;
type Prefix =
  | 'language' | 'start_tab' | 'pair_hosts' | 'qr_access' | 'ssh_hosts' | 'onboarding'
  | 'composer_stt' | 'desktop_prefs' | 'updates' | 'notify' | 'mcp'
  | 'agents_rescan' | 'agents_wsl' | 'agents_firewall' | 'agents_acp'
  | 'compute_colab' | 'compute_peripheral'
  | 'extensions_dirs' | 'extensions_hub'
  | 'appearance_presets' | 'appearance_sprites' | 'appearance_images';

const SPECS: readonly (readonly [string, SettingsSection, string, Prefix])[] = [
  ['language', 'general', 'language', 'language'],
  ['start-tab', 'general', 'start-tab', 'start_tab'],
  ['pair-hosts', 'general', 'access-actions', 'pair_hosts'],
  ['qr-access', 'general', 'access-actions', 'qr_access'],
  ['ssh-hosts', 'general', 'access-actions', 'ssh_hosts'],
  ['onboarding', 'general', 'access-actions', 'onboarding'],
  ['composer-stt', 'general', 'composer', 'composer_stt'],
  ['desktop-prefs', 'general', 'desktop', 'desktop_prefs'],
  ['updates', 'general', 'updates', 'updates'],
  ['notify', 'general', 'notify', 'notify'],
  ['mcp', 'general', 'mcp', 'mcp'],
  ['agents-rescan', 'agents', 'agents', 'agents_rescan'],
  ['agents-wsl', 'agents', 'agents', 'agents_wsl'],
  ['agents-firewall', 'agents', 'agents', 'agents_firewall'],
  ['agents-acp', 'agents', 'agents', 'agents_acp'],
  ['compute-colab', 'compute', 'compute', 'compute_colab'],
  ['compute-peripheral', 'compute', 'compute', 'compute_peripheral'],
  ['extensions-dirs', 'extensions', 'extensions-dirs', 'extensions_dirs'],
  ['extensions-hub', 'extensions', 'extensions-hub', 'extensions_hub'],
  ['appearance-presets', 'appearance', 'presets', 'appearance_presets'],
  ['appearance-sprites', 'appearance', 'sprites', 'appearance_sprites'],
  ['appearance-images', 'appearance', 'custom-images', 'appearance_images'],
];

function entryFrom(id: string, section: SettingsSection, targetId: string, prefix: Prefix): SettingSearchEntry {
  const tKey = `ss_${prefix}_t` as keyof SettingsDict;
  const dKey = `ss_${prefix}_d` as keyof SettingsDict;
  const kKey = `ss_${prefix}_k` as keyof SettingsDict;
  const rawKeys = `${zhSettings[kKey]} ${enSettings[kKey]}`.split(/\s+/).filter(Boolean);
  return {
    id,
    section,
    targetId,
    title: { 'zh-CN': zhSettings[tKey], en: enSettings[tKey] },
    desc: { 'zh-CN': zhSettings[dKey], en: enSettings[dKey] },
    keywords: Array.from(new Set(rawKeys)),
  };
}

export const SETTINGS_SEARCH_INDEX: readonly SettingSearchEntry[] = SPECS.map(([id, section, targetId, prefix]) =>
  entryFrom(id, section, targetId, prefix));

function scoreEntry(entry: SettingSearchEntry, tokens: readonly string[], lang: Language): number {
  const primaryTitle = entry.title[lang].toLowerCase();
  const otherTitle = entry.title[lang === 'zh-CN' ? 'en' : 'zh-CN'].toLowerCase();
  const desc = `${entry.desc['zh-CN']} ${entry.desc.en}`.toLowerCase();
  const keys = entry.keywords.map(k => k.toLowerCase());
  const haystack = `${primaryTitle} ${otherTitle} ${desc} ${keys.join(' ')} ${entry.section}`;

  let score = 0;
  for (const token of tokens) {
    if (!haystack.includes(token)) return 0;
    if (primaryTitle === token || keys.includes(token)) score += 100;
    else if (primaryTitle.startsWith(token) || otherTitle.startsWith(token)) score += 60;
    else if (primaryTitle.includes(token) || otherTitle.includes(token)) score += 40;
    else if (keys.some(k => k.includes(token))) score += 25;
    else score += 10;
  }
  return score;
}

export function searchSettings(query: string, locale: Language = 'zh-CN'): SettingSearchEntry[] {
  const tokens = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!tokens.length) return [];
  const lang: Language = locale === 'en' ? 'en' : 'zh-CN';
  return SETTINGS_SEARCH_INDEX
    .map((entry, index) => ({ entry, index, score: scoreEntry(entry, tokens, lang) }))
    .filter(item => item.score > 0)
    .sort((a, b) => b.score - a.score || a.index - b.index)
    .map(item => item.entry);
}
