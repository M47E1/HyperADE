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

export function clearOnboardingCompleted() {
  try { localStorage.removeItem(ONBOARDING_STORAGE_KEY); }
  catch { /* The current tab can still reopen setup. */ }
}

export type OnboardingStep = 0 | 1 | 2;
type Progress = { step: OnboardingStep; paused: boolean };
const progressKey = 'hyperade-onboarding-progress-v1';

export function loadOnboardingProgress(inSettings: boolean): Progress {
  try {
    const { step, paused } = JSON.parse(sessionStorage.getItem(progressKey) ?? '{}');
    return { step: step === 1 || step === 2 ? step : 0, paused: inSettings || paused === true };
  } catch { return { step: 0, paused: inSettings }; }
}

export function saveOnboardingProgress(progress?: Progress) {
  try {
    if (progress) sessionStorage.setItem(progressKey, JSON.stringify(progress));
    else sessionStorage.removeItem(progressKey);
  } catch { /* App state remains authoritative when storage is blocked. */ }
}
