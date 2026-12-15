import { useState } from 'preact/hooks';
import { useStore } from './state';
import type { Expression } from './types';
import { spriteFamily, spriteUrl } from './types';

export function Emblem() {
  return <svg class="emblem" viewBox="0 0 32 32" aria-hidden="true" fill="none">
    <path d="M7 3h14l8 8v14l-4 4H11l-8-8V7z" stroke="currentColor" stroke-width="1.8"/>
    <path d="m16 6 9 10-9 10-9-10zm-5 10h10m-5-5v10" stroke="currentColor" stroke-width="1.8"/>
  </svg>;
}

function PortraitImage({ src }: { src: string }) {
  const [status, setStatus] = useState<'pending' | 'loaded' | 'failed'>('pending');
  return <>{status !== 'loaded' && <Emblem/>}{status !== 'failed' && <img src={src} alt="" decoding="async"
    hidden={status !== 'loaded'} onLoad={() => setStatus('loaded')} onError={() => setStatus('failed')}/>}</>;
}

export function Portrait({ adapter, mood, className }: { adapter?: string; mood?: Expression; className: string }) {
  const enabled = useStore(state => state.theme.sprite_enabled);
  const preferred = useStore(state => state.theme.sprite_model);
  const preferredMood = useStore(state => state.theme.sprite_mood);
  const id = adapter || preferred;
  const src = spriteUrl(enabled, id, mood ?? (preferredMood === 'idle' ? 'smile' : preferredMood));
  return <span class={`portrait ${className}`} style={{ '--unit': spriteFamily(id)[1] }} aria-hidden="true">
    {src ? <PortraitImage key={src} src={src}/> : <Emblem/>}
  </span>;
}

export function nodeRtt(ms: unknown) {
  return typeof ms === 'number' && Number.isFinite(ms) && ms >= 0 ? `${ms} ms` : '—';
}
