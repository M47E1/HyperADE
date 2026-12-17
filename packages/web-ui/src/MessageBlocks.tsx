import { memo } from 'preact/compat';
import { useMemo, useState } from 'preact/hooks';
import { t, useScope } from './i18n/commander';
import { Art } from './Art';
import { ReplyReader } from './ReplyReader';
import { Modal, Notice } from './ui';
import type { AgentTarget, ContentBlock, Message, TurnMeta } from './types';
import type { Checkpoint } from './commanderOpsApi';

type Media = { node: string; preview: (url: string, label: string) => void; streaming: boolean };
export type DiffRequest = { seq?: number; path?: string };
type Diff = (request: DiffRequest) => void;

// Keep the canonical history rows intact. Only the active reply needs a live overlay.
export function projectTurn(rows: Message[], structured: Pick<Message, 'blocks' | 'meta'>, running: boolean) {
  const index = rows.length - 1;
  const last = rows[index];
  if (last?.role !== 'assistant') return [...rows, { role: 'assistant', text: '', ...structured } satisfies Message];
  // A completed Codex turn may have several assistant messages. A structured
  // snapshot in this turn already owns its blocks; only overlay turn metadata.
  let snapshotHasBlocks = Boolean(last.blocks?.length);
  for (let i = index - 1; !running && !snapshotHasBlocks && i >= 0 && rows[i].role !== 'user'; i--) {
    snapshotHasBlocks = rows[i].role === 'assistant' && Boolean(rows[i].blocks?.length);
  }
  const blocks = !running && snapshotHasBlocks ? last.blocks : structured.blocks ?? last.blocks;
  return [...rows.slice(0, index), { ...last, blocks, meta: { ...last.meta, ...structured.meta } }];
}

function Thinking({ block }: { block: Extract<ContentBlock, { kind: 'thinking' }> }) {
  const [open, setOpen] = useState(false);
  return <div class="cmd-block cmd-thinking">
    <button type="button" aria-expanded={open} onClick={() => setOpen(v => !v)}>
      {block.duration_ms == null ? t('blocks.thinking') : t('blocks.thinkingTime', { seconds: (block.duration_ms / 1000).toFixed(1) })}
    </button>
    {open ? <pre>{block.text}</pre> : null}
  </div>;
}

export function outputPreview(output: string) {
  // At most 8 KiB (UTF-8) and 120 lines, without cutting a code point.
  let end = 0, bytes = 0, lines = 1;
  for (const char of output) {
    const value = char.codePointAt(0)!;
    bytes += value < 128 ? 1 : value < 2048 ? 2 : value < 65536 ? 3 : 4;
    if (bytes > 8192 || (char === '\n' && ++lines > 120)) break;
    end += char.length;
  }
  return output.slice(0, end);
}

function ToolOutput({ output, truncated }: { output: string; truncated?: boolean }) {
  const [more, setMore] = useState(false);
  const initial = useMemo(() => outputPreview(output), [output]);
  return <>
    <pre>{more ? output : initial}</pre>
    {initial.length < output.length && <button type="button" aria-pressed={more} onClick={() => setMore(v => !v)}>
      {t(more ? 'blocks.showLess' : 'blocks.showMore')}
    </button>}
    {truncated && <small>{t('blocks.outputTruncated')}</small>}
  </>;
}

const toolStatus = { running: 'blocks.toolRunning', ok: 'blocks.toolOk', error: 'blocks.toolError' } as const;
function Tool({ block }: { block: Extract<ContentBlock, { kind: 'tool_call' }> }) {
  const [open, setOpen] = useState(false);
  return <div class="cmd-block cmd-tool">
    <div class="row wrap">
      <code>{block.name}</code>
      <span class="badge" data-status={block.status}>{t(toolStatus[block.status])}</span>
      {block.output && <button type="button" aria-expanded={open} onClick={() => setOpen(v => !v)}>{t('blocks.toolOutput')}</button>}
    </div>
    {block.summary && <small>{block.summary}</small>}
    {open && block.output ? <ToolOutput output={block.output} truncated={block.truncated}/> : null}
  </div>;
}

export function relativeDiffPath(path: string, workspaceRoot?: string) {
  if (!path || /[\x00-\x1f\x7f]/.test(path)) return;
  let relative = path.replaceAll('\\', '/');
  const windows = /^[A-Za-z]:|^\/\//.test(relative);
  if (windows || relative.startsWith('/')) {
    if (!workspaceRoot) return;
    const root = workspaceRoot.replaceAll('\\', '/').replace(/\/+$/, '') + '/';
    const matches = windows ? relative.toLowerCase().startsWith(root.toLowerCase()) : relative.startsWith(root);
    if (!matches) return;
    relative = relative.slice(root.length);
  }
  relative = relative.replace(/^(?:\.\/)+/, '');
  if (relative.includes(':') || relative.split('/').some(part => !part || part === '.' || part === '..' || part.toLowerCase() === '.git')) return;
  return relative;
}

export function MessageBlocks({ message, onDiff, workspaceRoot, ...media }: Media & {
  message: Message; onDiff?: (path: string) => void; workspaceRoot?: string;
}) {
  const blocks = useMemo(() => {
    const grouped: ContentBlock[] = [];
    for (const block of message.blocks ?? []) {
      const last = grouped.at(-1);
      if (block.kind === 'text' && last?.kind === 'text') last.text += block.text;
      else grouped.push(block.kind === 'text' ? { ...block } : block);
    }
    // Preserve non-text blocks and their position relative to confirmed text.
    // The flat reply is authoritative when available (streaming and bounded snapshots).
    if (!grouped.length || !message.text) return grouped;
    const rendered: ContentBlock[] = [];
    let cursor = 0;
    for (const block of grouped) {
      if (block.kind !== 'text') { rendered.push(block); continue; }
      const at = message.text.indexOf(block.text, cursor);
      if (at < 0) continue;
      const end = at + block.text.length;
      rendered.push({ kind: 'text', text: message.text.slice(cursor, end) });
      cursor = end;
    }
    if (cursor < message.text.length) {
      const last = rendered.at(-1);
      if (last?.kind === 'text') last.text += message.text.slice(cursor);
      else rendered.push({ kind: 'text', text: message.text.slice(cursor) });
    }
    return rendered;
  }, [message.blocks, message.text]);
  if (!blocks.length) return <ReplyReader text={message.text} {...media}/>;
  return <div class="cmd-blocks stack">
    {blocks.map((block, i) => {
      switch (block.kind) {
        case 'text': return <ReplyReader key={i} text={block.text} {...media}/>;
        case 'thinking': return <Thinking key={i} block={block}/>;
        case 'tool_call': return <Tool key={i} block={block}/>;
        case 'file_change': {
          const path = relativeDiffPath(block.path, workspaceRoot);
          return <button type="button" class="cmd-file-chip" key={i} disabled={!onDiff || !path}
          onClick={onDiff && path ? () => onDiff(path) : undefined} title={path ? t('blocks.viewFile', { path }) : undefined}>
          <span class="badge">{block.status}</span><code>{block.path}</code>
          {t('blocks.lineCounts', { additions: block.additions ?? 0, deletions: block.deletions ?? 0 })}
        </button>;
        }
      }
    })}
  </div>;
}

export function TurnDiffPill({ seq, meta, checkpoint, disabled, onDiff, onRestore }: {
  seq: number; meta?: TurnMeta; checkpoint?: Checkpoint; disabled: boolean; onDiff: Diff; onRestore: (seq: number) => void;
}) {
  const files = checkpoint?.files_changed ?? meta?.files_changed;
  const additions = checkpoint?.additions ?? meta?.additions;
  const deletions = checkpoint?.deletions ?? meta?.deletions;
  return <div class="cmd-turn-diff row wrap">
    <span>{files == null ? t('checkpoint.turnDiff') : t('checkpoint.modifiedFiles', { count: files })}</span>
    {additions != null && deletions != null && <span>{t('blocks.lineCounts', { additions, deletions })}</span>}
    <button type="button" onClick={() => onDiff({ seq })}>{t('checkpoint.viewDiff')}</button>
    <button type="button" disabled={disabled} onClick={() => onRestore(seq)}>{t('checkpoint.restore')}</button>
  </div>;
}

export function RestoreCheckpointDialog({ seq, busy, disabled, error, close, confirm }: {
  seq: number; busy: boolean; disabled: boolean; error: string; close: () => void; confirm: () => void;
}) {
  return <Modal title={t('checkpoint.restoreTitle', { seq })} close={close} busy={busy}>
    <div class="stack">
      <p>{t('checkpoint.restoreExplanation')}</p>
      {error && <Notice error>{error}</Notice>}
      <div class="row wrap">
        <button type="button" autoFocus disabled={busy} onClick={close}>{t('cmd.cancel')}</button>
        <button type="button" disabled={disabled} onClick={confirm}>{t('checkpoint.restore')}</button>
      </div>
    </div>
  </Modal>;
}

export const MessageRow = memo(function MessageRow({ message, target, author, preview, streaming,
  checkpoint, checkpointAvailable, diff, restore, workspaceDiff, workspaceRoot }: {
  message: Message; target: AgentTarget; author: string; preview: Media['preview']; streaming: boolean;
  checkpoint?: Checkpoint; checkpointAvailable: boolean; diff: Diff; restore?: (seq: number) => void;
  workspaceDiff: boolean; workspaceRoot?: string;
}) {
  useScope();
  const { role, text, meta } = message;
  const seq = checkpointAvailable ? meta?.checkpoint_seq ?? checkpoint?.seq : undefined;
  return <article class="cmd-message-row" data-role={role}>
    {role === 'assistant' && <Art family={target.adapter} expression={streaming ? 'focus' : undefined} className="msg-ava-pop"/>}
    <div class="msg-body"><span class="message-author">{author}</span>
      {role === 'assistant' ? <>
        <MessageBlocks message={message} node={target.node} preview={preview} streaming={streaming} workspaceRoot={workspaceRoot}
          onDiff={seq != null || workspaceDiff ? path => diff({ seq, path }) : undefined}/>
        {seq != null && <TurnDiffPill seq={seq} meta={meta} checkpoint={checkpoint} disabled={!restore}
          onDiff={diff} onRestore={id => restore?.(id)}/>}
      </> : <div class="prose-line">{text}</div>}
    </div>
  </article>;
});
