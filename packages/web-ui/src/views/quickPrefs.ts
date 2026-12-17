import { useState } from 'preact/hooks';
import { errorText, writeTheme } from '../api';
import { getState, mutateTheme, useStore } from '../state';
import type { ThemeConfig } from '../types';

export function useQuickPreferences(disabled = false) {
  const epoch = useStore(state => state.epoch);
  const [savingPreference, setSavingPreference] = useState(false);
  const [preferenceError, setPreferenceError] = useState('');

  async function changePreference(patch: Pick<Partial<ThemeConfig>, 'sprite_enabled' | 'locale'>) {
    if (disabled || savingPreference || !getState().themeLoaded) return;
    setSavingPreference(true); setPreferenceError('');
    try { await mutateTheme(epoch, () => writeTheme(patch)); }
    catch (error) { setPreferenceError(errorText(error)); }
    finally { setSavingPreference(false); }
  }

  return { changePreference, savingPreference, preferenceError };
}
