import { t as tx, useScope } from '../i18n/settings';
import { useEffect, useRef, useState } from 'preact/hooks';
import { errorText, writeTheme } from '../api';
import { getState, mutateTheme, useStore } from '../state';

export default function InlineDescription({ descKey, fallback, close }: {
  descKey: string; fallback: string; close: () => void;
}) {
  useScope();
  const epoch = useStore(state => state.epoch);
  const [draft, setDraft] = useState(() => getState().theme.agent_descriptions?.[descKey] ?? '');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const committing = useRef(false);
  const cancelled = useRef(false);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { input.current?.select(); }, []);

  async function save() {
    if (cancelled.current || committing.current) return;
    const next = draft.trim();
    if (next === (getState().theme.agent_descriptions?.[descKey] ?? '')) { close(); return; }
    if ([...next].length > 60) { setError(tx('desc.maxLengthError')); return; }
    committing.current = true; setBusy(true); setError('');
    try { await mutateTheme(epoch, () => writeTheme({ agent_descriptions: { [descKey]: next } })); close(); }
    catch (err) { setError(errorText(err)); }
    finally { committing.current = false; setBusy(false); }
  }

  return <div onClick={event => event.stopPropagation()}>
    <input ref={input} type="text" aria-label={tx('desc.editAriaLabel')} placeholder={fallback} value={draft} maxLength={120}
      style={{ width: '100%', minWidth: 0 }} readOnly={busy} onInput={event => setDraft(event.currentTarget.value)}
      onBlur={() => void save()} onKeyDown={event => {
        if (event.isComposing || committing.current) return;
        if (event.key === 'Enter') { event.preventDefault(); void save(); }
        else if (event.key === 'Escape') { event.preventDefault(); cancelled.current = true; close(); }
      }}/>
    {error && <small role="alert">{error}</small>}
  </div>;
}
