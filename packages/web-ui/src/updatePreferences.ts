const key = 'hyperade-auto-check-updates';

export function autoCheckUpdates() {
  try { return localStorage.getItem(key) === '1'; } catch { return false; }
}

export function saveAutoCheckUpdates(enabled: boolean) {
  try { localStorage.setItem(key, enabled ? '1' : '0'); return true; }
  catch { return false; }
}
