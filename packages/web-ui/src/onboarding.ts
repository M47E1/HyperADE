export const ONBOARDING_STORAGE_KEY = 'hyperade-onboarded-v1';

export function hasCompletedOnboarding() {
  try { return localStorage.getItem(ONBOARDING_STORAGE_KEY) === '1'; }
  catch { return false; }
}

export function markOnboardingCompleted() {
  try { localStorage.setItem(ONBOARDING_STORAGE_KEY, '1'); }
  catch { /* Storage can be unavailable. */ }
}
