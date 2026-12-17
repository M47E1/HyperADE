import { createPortal, lazy, Suspense } from 'preact/compat';
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'preact/hooks';
import type { JSX } from 'preact';
import { t as tx, useScope } from '../i18n/commander';
import type { DiffPaneProps } from './DiffPane';
import '../diff.css';

const DiffPane = lazy(() => import('./DiffPane'));
const DESKTOP = '(min-width: 1200px)';
const WIDTH_KEY = 'hyperade:diff-dock-width';
const MIN = 360;
const maxWidth = () => Math.floor(window.innerWidth * 0.55);
const clamp = (width: number) => Math.min(maxWidth(), Math.max(MIN, Math.round(width)));

function readWidth() {
  try {
    const value = Number(localStorage.getItem(WIDTH_KEY));
    if (Number.isFinite(value) && value > 0) return value;
  } catch { /* Keep the default if storage is unavailable. */ }
  return 520;
}

export default function GitDiffModal(props: DiffPaneProps & { close: () => void }) {
  useScope();
  const { close, checkpointSeq, workspaceName, workspaceId } = props;
  const [dock, setDock] = useState(() => window.matchMedia(DESKTOP).matches);
  const [width, setWidth] = useState(readWidth);
  const [max, setMax] = useState(maxWidth);
  // The host moves between landmarks; the portal keeps the pane mounted.
  const [surface] = useState(() => {
    const element = document.createElement('div');
    element.className = 'diff-surface';
    return element;
  });
  const drag = useRef<{ id: number; x: number; width: number }>();
  const aside = useRef<HTMLElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const headingId = useId();
  const dialogId = useId();
  useEffect(() => {
    const media = window.matchMedia(DESKTOP);
    const sync = () => { setDock(media.matches); setMax(maxWidth()); };
    sync();
    media.addEventListener('change', sync);
    window.addEventListener('resize', sync);
    return () => {
      media.removeEventListener('change', sync);
      window.removeEventListener('resize', sync);
    };
  }, []);
  useLayoutEffect(() => {
    const trigger = document.activeElement;
    return () => {
      if (dialog.current?.open) dialog.current.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, []);
  useLayoutEffect(() => {
    const drawer = dock ? null : dialog.current;
    const host = dock ? aside.current : drawer;
    if (!host) return;
    host.appendChild(surface);
    drawer?.showModal();
    closeButton.current?.focus();
    return () => { if (drawer?.open) drawer.close(); };
  }, [dock, surface]);

  function resize(value: number) {
    const next = clamp(value);
    setWidth(next);
    try { localStorage.setItem(WIDTH_KEY, String(next)); } catch { /* Keep the in-memory width. */ }
  }

  const shown = Math.min(max, Math.max(MIN, width));
  const title = checkpointSeq == null ? tx('diff.modalTitle', { workspace: workspaceName || workspaceId })
    : tx('checkpoint.diffTitle', { seq: checkpointSeq });
  return <div class="cmd-diff-slot" data-dock={dock} style={{ '--diff-width': shown + 'px' } as JSX.CSSProperties}>
    {dock && <div class="diff-resizer" role="separator" tabIndex={0} aria-orientation="vertical"
      aria-label={tx('diff.resize')} aria-controls={dialogId} aria-valuemin={MIN} aria-valuemax={Math.max(MIN, max)} aria-valuenow={shown}
      onPointerDown={event => {
        if (event.button !== 0 || drag.current) return;
        event.currentTarget.setPointerCapture(event.pointerId);
        drag.current = { id: event.pointerId, x: event.clientX, width: shown };
      }}
      onPointerMove={event => {
        const active = drag.current;
        if (active?.id === event.pointerId) resize(active.width + active.x - event.clientX);
      }}
      onLostPointerCapture={() => { drag.current = undefined; }}
      onKeyDown={event => {
        const next = event.key === 'ArrowLeft' ? shown + 24 : event.key === 'ArrowRight' ? shown - 24
          : event.key === 'Home' ? MIN : event.key === 'End' ? max : undefined;
        if (next != null) { event.preventDefault(); resize(next); }
      }}/>}
    {dock ? <aside id={dialogId} ref={aside} class="cmd-diff-dock" aria-labelledby={headingId}
      onKeyDown={event => {
        if (!event.defaultPrevented && event.key === 'Escape' && !(event.target as Element)?.closest('dialog')) close();
      }}/> : <dialog id={dialogId} ref={dialog} class="cmd-diff-dialog" aria-labelledby={headingId}
        onClick={event => { if (event.target === event.currentTarget) close(); }}
        onCancel={event => { event.preventDefault(); close(); }}/>}
    {createPortal(<>
        <header class="row spread diff-heading">
          <h2 id={headingId}>{title}</h2>
          <button ref={closeButton} type="button" onClick={close}>{tx('diff.close')}</button>
        </header>
        <Suspense fallback={<p role="status">{tx('diff.loading')}</p>}><DiffPane {...props} drawer={!dock}/></Suspense>
    </>, surface)}
  </div>;
}
