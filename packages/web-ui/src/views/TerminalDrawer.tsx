import { memo } from 'preact/compat';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { createAnsiBuffer, type AnsiSpan } from '../ansi';
import { createTerminal, terminalSession, type TerminalSize } from '../commanderOpsApi';
import { t } from '../i18n';
import './terminal.css';

type Session = ReturnType<typeof terminalSession>;
type Output = ReturnType<typeof createAnsiBuffer>;
type Phase = 'connectingNow' | 'live' | 'retrying' | 'terminalStartFailed' | 'terminalDisconnected' | { code: number | null };
type Notice = 'terminalInputFailed' | 'terminalResizeFailed' | 'terminalCopyFailed' | 'copied';
const keys: Record<string, string> = {
  Enter: '\r', Backspace: '\x7f', Tab: '\t', Escape: '\x1b', Home: '\x1b[H', End: '\x1b[F',
  ArrowUp: '\x1b[A', ArrowDown: '\x1b[B', ArrowRight: '\x1b[C', ArrowLeft: '\x1b[D',
};
const controls: Record<string, string> = { c: '\x03', d: '\x04', l: '\x0c' };

function inputQueue(session: Session, signal: AbortSignal, notify: (message: Notice) => void) {
  const encoder = new TextEncoder();
  const bytes = new Uint8Array(16 * 1024);
  let pending = '';
  let timer: number | undefined;
  let sending = false;

  function discard() {
    pending = '';
    clearTimeout(timer);
    timer = undefined;
  }
  signal.addEventListener('abort', discard);

  async function flush() {
    timer = undefined;
    if (sending) return;
    sending = true;
    try {
      while (pending && timer === undefined && !signal.aborted) {
        // encodeInto stops before a partial UTF-8 character; read counts UTF-16 units.
        const { read, written } = encoder.encodeInto(pending, bytes);
        pending = pending.slice(read);
        await session.input(btoa(String.fromCharCode(...bytes.subarray(0, written))), signal);
      }
    } catch {
      // A failed write may have executed. Never replay it or submit a command tail alone.
      discard();
      if (!signal.aborted) notify('terminalInputFailed');
    } finally { sending = false; }
  }

  return (text: string) => {
    if (!text || signal.aborted) return;
    pending += text;
    timer ??= window.setTimeout(flush, 16);
  };
}

function measure(screen: HTMLElement, cell: HTMLElement): TerminalSize {
  const { width, height } = cell.getBoundingClientRect();
  return {
    cols: Math.max(20, Math.min(300, Math.floor(screen.clientWidth / (width || 8)))),
    rows: Math.max(5, Math.min(100, Math.floor(screen.clientHeight / (height || 20)))),
  };
}

function watchSize(session: Session, signal: AbortSignal, screen: HTMLElement, cell: HTMLElement,
  size: TerminalSize, notify: (message: Notice) => void) {
  let timer: number | undefined;
  let writes = Promise.resolve();
  const observer = new ResizeObserver(() => {
    if (signal.aborted) return;
    clearTimeout(timer);
    timer = window.setTimeout(() => {
      writes = writes.then(async () => {
        if (signal.aborted) return;
        const next = measure(screen, cell);
        if (next.cols === size.cols && next.rows === size.rows) return;
        await session.resize(next, signal);
        size = next;
      }).catch(() => { if (!signal.aborted) notify('terminalResizeFailed'); });
    }, 150);
  });
  observer.observe(screen);
  observer.observe(cell);
  signal.addEventListener('abort', () => { observer.disconnect(); clearTimeout(timer); });
}

function watchStream(session: Session, lifetime: AbortController, output: Output,
  setPhase: (phase: Phase) => void, paint: () => void, dropped: () => void) {
  const delays = [500, 1000, 2000, 4000, 8000];
  let offset = 0;
  let failures = 0;
  let decoder = new TextDecoder('utf-8');
  let active: EventSource | undefined;
  let retry: number | undefined;
  lifetime.signal.addEventListener('abort', () => {
    clearTimeout(retry);
    active?.close();
    active = undefined;
  });

  function connect() {
    const stream = active = new EventSource(session.stream(offset));
    stream.onopen = () => { if (stream === active) setPhase('live'); };
    stream.onerror = reconnect;

    function reconnect() {
      if (stream !== active) return;
      stream.close(); // Native retries would reuse the original since= cursor.
      active = undefined;
      if (failures === delays.length) {
        lifetime.abort();
        setPhase('terminalDisconnected');
        return;
      }
      setPhase('retrying');
      retry = window.setTimeout(connect, delays[failures++]);
    }

    function receive(event: MessageEvent) {
      if (stream !== active) return;
      try {
        const frame = JSON.parse(event.data);
        if (!Number.isSafeInteger(frame.offset) || frame.offset < 0) return reconnect();
        if (event.type === 'dropped') {
          decoder = new TextDecoder('utf-8');
          output.clear();
          dropped();
        } else if (event.type === 'data') {
          if (typeof frame.data_b64 !== 'string') return reconnect();
          const bytes = Uint8Array.from(atob(frame.data_b64), ch => ch.charCodeAt(0));
          // The server reports the byte position immediately AFTER this frame.
          if (offset + bytes.length !== frame.offset) return reconnect();
          output.push(decoder.decode(bytes, { stream: true }));
        } else {
          output.push(decoder.decode());
          lifetime.abort();
          setPhase({ code: Number.isInteger(frame.code) ? frame.code : null });
        }
        offset = frame.offset;
        failures = 0;
        paint();
      } catch { reconnect(); }
    }
    stream.addEventListener('data', receive);
    stream.addEventListener('dropped', receive);
    stream.addEventListener('exit', receive);
  }
  connect();
}

async function copyOutput(dialog: HTMLDialogElement, text: string) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // Elements outside a modal dialog cannot receive focus or selection.
    if (!dialog.open) return;
    const field = document.createElement('textarea');
    field.className = 'sr-only';
    field.readOnly = true;
    field.value = text;
    dialog.append(field);
    try {
      field.select();
      if (!document.execCommand('copy')) throw new Error();
    } finally { field.remove(); }
  }
}

const TerminalLine = memo(({ line }: { line: AnsiSpan[] }) =>
  <div class="terminal-line">{line.map(({ text, fg, bg, bold, underline, inverse }, i) =>
    <span key={i} style={{
      color: inverse ? bg ?? 'var(--terminal-bg)' : fg,
      backgroundColor: inverse ? fg ?? 'var(--terminal-fg)' : bg,
      fontWeight: bold ? 'bold' : undefined, textDecoration: underline ? 'underline' : undefined,
    }}>{text}</span>)}</div>);

export default function TerminalDrawer({ node, workspace, close, onNotice }: {
  node: string; workspace: string; close: () => void; onNotice: (message: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const screen = useRef<HTMLDivElement>(null);
  const cell = useRef<HTMLSpanElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const composing = useRef(false);
  const pinned = useRef(true);
  const send = useRef<(text: string) => void>();
  const [output] = useState(createAnsiBuffer);
  const [lines, setLines] = useState(output.snapshot);
  const [cwd, setCwd] = useState('');
  const [phase, setPhase] = useState<Phase>('connectingNow');
  const [notice, notify] = useState<Notice>();
  const [dropped, setDropped] = useState(false);
  const live = phase === 'live';
  const error = notice === 'copied' ? undefined : notice;

  useLayoutEffect(() => {
    const panel = dialog.current!, viewport = screen.current!, probe = cell.current!;
    const trigger = document.activeElement;
    panel.showModal();
    const lifetime = new AbortController();
    let session: Session | undefined;
    let frame: number | undefined;
    const paint = () => {
      frame ??= requestAnimationFrame(() => { frame = undefined; setLines(output.snapshot()); });
    };
    const remove = (target: Session) => {
      void target.close().catch((err: unknown) => {
        const status = (err as { status?: number } | null)?.status;
        if (status !== 403 && status !== 404) onNotice(t('terminalCloseFailed'));
      });
    };

    // Let a pending create return its ID so even a drawer closed mid-request can delete it.
    void createTerminal(node, workspace, measure(viewport, probe)).then(info => {
      session = terminalSession(node, info.terminal_id);
      if (lifetime.signal.aborted) return remove(session);
      setCwd(info.cwd_name);
      send.current = inputQueue(session, lifetime.signal, notify);
      watchSize(session, lifetime.signal, viewport, probe, info, notify);
      watchStream(session, lifetime, output, setPhase, paint, () => setDropped(true));
    }).catch(() => {
      if (!lifetime.signal.aborted) { lifetime.abort(); setPhase('terminalStartFailed'); }
    });
    return () => {
      lifetime.abort();
      if (frame !== undefined) cancelAnimationFrame(frame);
      if (session) remove(session);
      panel.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, [node, workspace]);

  useLayoutEffect(() => { if (live) input.current?.focus(); }, [live]);
  useLayoutEffect(() => {
    if (pinned.current && screen.current) screen.current.scrollTop = screen.current.scrollHeight;
  }, [lines]);
  useEffect(() => {
    if (notice !== 'copied') return;
    const timer = setTimeout(() => notify(undefined), 1800);
    return () => clearTimeout(timer);
  }, [notice]);

  return <dialog ref={dialog} class="terminal-drawer" aria-label={t('terminalTitle')}
    onCancel={event => { event.preventDefault(); close(); }}>
    <header class="row">
      <strong>{t('terminalTitle')}</strong><bdi title={cwd}>{cwd}</bdi>
      <span role="status">{live ? null : typeof phase === 'string' ? t(phase) :
        t('terminalExit', { code: phase.code ?? t('usageMissing') })}</span>
      <button type="button" onClick={() => {
        output.erase(); setLines(output.snapshot()); setDropped(false); input.current?.focus();
      }}>{t('terminalClear')}</button>
      <button type="button" onClick={async () => {
        try { await copyOutput(dialog.current!, output.toPlainText()); notify('copied'); }
        catch { notify('terminalCopyFailed'); }
      }}>{t(notice === 'copied' ? 'copied' : 'terminalCopy')}</button>
      <button type="button" onClick={close}>{t('close')}</button>
    </header>
    {(dropped || error) && <div class="terminal-notice row" role="status">
      {dropped && <span>{t('terminalDropped')}</span>}{error && <span>{t(error)}</span>}
    </div>}
    <div class="terminal-screen" ref={screen} onClick={() => {
      if (window.getSelection()?.isCollapsed) input.current?.focus();
    }} onScroll={({ currentTarget: el }) => {
      pinned.current = el.scrollHeight - el.clientHeight - el.scrollTop < 4;
    }}>
      <span ref={cell} class="terminal-cell" aria-hidden="true">M</span>
      {lines.map((line, i) => <TerminalLine key={output.firstLine + i} line={line}/>)}
    </div>
    <textarea ref={input} rows={1} disabled={!live} spellcheck={false} autoComplete="off" autoCapitalize="off"
      style={!live ? { overflowX: 'hidden' } : undefined} aria-label={t('terminalInput')} placeholder={live ? t('terminalInput') : ''}
      onKeyDown={event => {
        if (composing.current || event.isComposing || event.keyCode === 229 || event.altKey || event.metaKey ||
            (event.shiftKey && event.key === 'Tab')) return;
        const data = event.ctrlKey ? controls[event.key.toLowerCase()] : keys[event.key];
        if (data) { event.preventDefault(); send.current?.(data); }
      }}
      onPaste={event => { event.preventDefault(); send.current?.(event.clipboardData?.getData('text/plain') ?? ''); }}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={event => {
        composing.current = false;
        send.current?.(event.data);
        event.currentTarget.value = '';
      }}
      onInput={event => {
        if (composing.current || event.isComposing) return;
        if (event.inputType !== 'insertFromComposition' && event.inputType !== 'insertCompositionText')
          send.current?.(event.currentTarget.value);
        event.currentTarget.value = '';
      }}/>
  </dialog>;
}
