export function Emblem() {
  return <svg class="emblem" viewBox="0 0 32 32" aria-hidden="true" fill="none">
    <path d="M7 3h14l8 8v14l-4 4H11l-8-8V7z" stroke="currentColor" stroke-width="1.8"/>
    <path d="m16 6 9 10-9 10-9-10zm-5 10h10m-5-5v10" stroke="currentColor" stroke-width="1.8"/>
  </svg>;
}

export function nodeRtt(ms: unknown) {
  return typeof ms === 'number' && Number.isFinite(ms) && ms >= 0 ? `${ms} ms` : '—';
}
