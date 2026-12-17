import { t, type Key } from './i18n';
const roleHint: Record<string, Key> = {
  codex: 'codexRole',
  'agy-acp': 'agyRole',
  'claude-code': 'claudeRole',
  dsh: 'dshRole',
  opencode: 'openRole',
  'gemini-cli': 'geminiRole',
  'kimi-code': 'kimiRole',
  'qwen-code': 'qwenRole',
  'pi-rpc': 'piRole',
};

export const describedAdapters = Object.keys(roleHint);
const own = (map: Record<string, string> | undefined, key: string) =>
  map && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
export const defaultAgentDescription = (adapter: string) => Object.hasOwn(roleHint, adapter) ? t(roleHint[adapter]) : undefined;

export function agentDescription(
  descriptions: Record<string, string> | undefined, node: string, adapter: string, features: string[], name: string,
) {
  return own(descriptions, node + ':' + adapter) || own(descriptions, adapter) ||
    defaultAgentDescription(adapter) || features.join(' · ') || name;
}
