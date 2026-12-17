import { t } from './i18n';
const roleHint = {
  codex: 'agent.desc.codex',
  'agy-acp': 'agent.desc.agyAcp',
  'claude-code': 'agent.desc.claudeCode',
  dsh: 'agent.desc.dsh',
  opencode: 'agent.desc.opencode',
  'gemini-cli': 'agent.desc.geminiCli',
  'kimi-code': 'agent.desc.kimiCode',
  'qwen-code': 'agent.desc.qwenCode',
  'pi-rpc': 'agent.desc.piRpc',
} as const;

export const describedAdapters = Object.keys(roleHint);
const own = (map: Record<string, string> | undefined, key: string) =>
  map && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
export const defaultAgentDescription = (adapter: string) => Object.hasOwn(roleHint, adapter)
  ? t(roleHint[adapter as keyof typeof roleHint]) : undefined;

export function agentDescription(
  descriptions: Record<string, string> | undefined, node: string, adapter: string, features: string[], name: string,
) {
  return own(descriptions, node + ':' + adapter) || own(descriptions, adapter) ||
    defaultAgentDescription(adapter) || features.join(' · ') || name;
}
