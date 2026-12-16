const roleHint: Record<string, string> = {
  codex: 'OpenAI · 代码执行终端',
  'agy-acp': 'Antigravity · 多端指挥席',
  'claude-code': 'Claude Code · 协作代理',
  dsh: 'DeepSeek · 推理代理',
  opencode: 'OpenCode · 多模型编程代理',
  'gemini-cli': 'Gemini · 编程与多模态助手',
  'kimi-code': 'Kimi · 代码助手',
  'qwen-code': '通义千问 · 代码助手',
  'pi-rpc': 'Pi · 终端编程代理',
};

export const describedAdapters = Object.keys(roleHint);
const own = (map: Record<string, string> | undefined, key: string) =>
  map && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
export const defaultAgentDescription = (adapter: string) => own(roleHint, adapter);

export function agentDescription(
  descriptions: Record<string, string> | undefined, node: string, adapter: string, features: string[], name: string,
) {
  return own(descriptions, node + ':' + adapter) || own(descriptions, adapter) ||
    defaultAgentDescription(adapter) || features.join(' · ') || name;
}
