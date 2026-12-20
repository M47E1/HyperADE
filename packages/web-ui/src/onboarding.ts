import type { MeshAdapter } from './types';

type AgentNode = { adapters: MeshAdapter[] };

export function isAvailableAgent(agent: Pick<MeshAdapter, 'online' | 'probe_status'>): boolean {
  // Older snapshots and demo adapters can have just an id.
  return agent.online !== false && agent.probe_status !== 'not_installed' && agent.probe_status !== 'error';
}

export const availableLocalAgents = (node?: AgentNode) => node?.adapters.filter(isAvailableAgent) ?? [];
export const countAvailableAgents = (node?: AgentNode) => availableLocalAgents(node).length;
export const hasAvailableAgents = (node: AgentNode) => node.adapters.some(isAvailableAgent);

export const ONBOARDING_STORAGE_KEY = 'hyperade-onboarded-v1';

export function hasCompletedOnboarding() {
  try { return localStorage.getItem(ONBOARDING_STORAGE_KEY) === '1'; }
  catch { return false; }
}

export function markOnboardingCompleted() {
  try { localStorage.setItem(ONBOARDING_STORAGE_KEY, '1'); }
  catch { /* Storage can be unavailable. */ }
}
