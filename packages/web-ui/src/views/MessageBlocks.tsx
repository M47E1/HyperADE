import { useEffect, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { readCheckpointDiff, readCheckpoints, restoreCheckpoint, type GitAction, type Patch } from '../commanderOpsApi';
import { t, translationFailed } from '../i18n';
import { ReplyReader, type MediaProps } from '../ReplyReader';
import { visibleMessages } from '../replyText';
import { readGitDiff } from '../routeApi';
import type { LiveThread } from '../state';
import type { AgentTarget, Checkpoint, ContentBlock, Message, TurnMeta } from '../types';
import { Modal, Notice } from '../ui';

type Links = Map<number, { user: string; seq: number }>;

export function checkpointSeq({ turn, checkpoint, metrics }: LiveThread) {
  return turn && checkpoint?.turn_id === turn ? checkpoint.seq : metrics?.checkpoint_seq;
}

export function finalProjection(live: LiveThread) {
  return !live.running && (live.detailVersion ?? 0) >= (live.runningVersion ?? 0);
}

function linkFiles(rows: Message[], start: number, end: number, seq: number) {
  for (let i = start; i < end; i++) {
    const row = rows[i];
    if (row.role === 'assistant' && row.blocks?.some(b => b.kind === 'file_change') && row.meta?.checkpoint_seq !== seq)
      rows[i] = { ...row, meta: { ...row.meta, checkpoint_seq: seq } };
  }
}

// A projection can split one turn across several assistant rows. Remember the
// confirmed link when that group moves into the memoized history prefix.
export function splitHistory(history: Message[] = [], links: Links = new Map(), seq?: number, prompt?: string) {
  const rows = history.filter(row => row.text.trim() || row.blocks?.length);
  let start = 0;
  let projected: number | undefined;
  for (let end = 1; end <= rows.length; end++) {
    projected ??= rows[end - 1].meta?.checkpoint_seq;
    if (end < rows.length && rows[end].role !== 'user') continue;
    const user = rows[start].id ?? rows[start].text;
    const saved = links.get(start);
    const latest = end === rows.length && (!prompt || prompt === rows[start].text);
    const known = (latest ? seq : undefined) ?? projected ?? (saved?.user === user ? saved.seq : undefined);
    if (known) {
      links.set(start, { user, seq: known });
      linkFiles(rows, start, end, known);
    }
    if (end < rows.length) { start = end; projected = undefined; }
    else projected = latest ? known : undefined;
  }
  return { earlier: rows.slice(0, start), tail: rows.slice(start), projected };
}

// TurnBlocks is bounded independently of message.text. Keep any answer beyond
// the block budget, including the tail of a partially clipped text block.
function completeBlocks({ text, blocks = [] }: Message): ContentBlock[] {
  if (!text) return blocks;
  const shown = blocks.map(b => b.kind === 'text' ? b.text : '').join('');
  if (shown.includes(text.trim())) return blocks;
  let offset = 0;
  const result = blocks.map(block => {
    if (block.kind !== 'text') return block;
    const part = block.text.trim();
    const index = text.indexOf(part, offset);
    if (index < 0) return block;
    const gap = text.slice(offset, index);
    offset = index + part.length;
    return gap.trim() ? { ...block, text: gap + block.text } : block;
  });
  const rest = text.slice(offset);
  if (!rest.trim()) return result;
  const last = result.at(-1);
  if (offset && last?.kind === 'text') result[result.length - 1] = { kind: 'text', text: last.text.trimEnd() + rest };
  else result.push({ kind: 'text', text: rest });
  return result;
}

function mergeBlocks(snapshot: Message[], stream: ContentBlock[]) {
  if (!snapshot.length) return stream;
  const blocks = snapshot.flatMap(completeBlocks);
  const calls = new Map<string, number>();
  blocks.forEach((block, i) => { if (block.kind === 'tool_call') calls.set(block.call_id, i); });
  const end = blocks.length;
  let from = 0;
  for (const block of stream) {
    if (block.kind === 'tool_call') {
      const index = calls.get(block.call_id) ?? blocks.length;
      blocks[index] = block;
      from = Math.max(from, index + 1);
      continue;
    }
    while (from < end) {
      const old = blocks[from];
      if (block.kind === 'file_change' && old.kind === 'file_change' && old.path === block.path) break;
      if ('text' in block && old.kind === block.kind &&
          (from === end - 1 || old.text.includes(block.text) || block.text.startsWith(old.text))) break;
      from++;
    }
    const old = blocks[from++];
    if (!old) blocks.push(block);
    else if ('text' in old && 'text' in block) {
      // Use the same suffix/prefix overlap as replayed text deltas.
      const parts = visibleMessages([{ role: 'assistant', text: old.text }], undefined, [{ id: '', replay: block.text, text: '' }]);
      blocks[from - 1] = { ...old, ...block, text: parts.map(row => row.text).join('') };
    }
  }
  return blocks;
}

export function turnMessages(tail: Message[], live: LiveThread) {
  const { prompt, messages, blocks, metrics } = live;
  let rows = visibleMessages(tail, prompt, []);
  const startOfTurn = rows.length > tail.length ? rows.length : 0;
  // An idle projection read after the terminal event wins, even when it
  // deliberately omits blocks for a single plain-text answer.
  const final = finalProjection(live) && rows.at(-1)?.role === 'assistant';
  if (!final && blocks?.length) {
    let start = rows.length;
    while (start && rows[start - 1].role === 'assistant') start--;
    const snapshot = rows.slice(start);
    const text = messages.map(row => (row.replay ?? '') + row.text).join('');
    rows = [...rows.slice(0, start), { role: 'assistant', text, blocks: mergeBlocks(snapshot, blocks), meta: snapshot.at(-1)?.meta }];
  } else if (!final && messages.length) rows = visibleMessages(rows, undefined, messages);
  const last = rows.at(-1);
  const seq = checkpointSeq(live);
  if (last?.role !== 'assistant' || (!metrics && !seq)) return rows;
  const meta = { ...last.meta, ...metrics };
  if (seq) meta.checkpoint_seq = seq;
  rows = [...rows.slice(0, -1), { ...last, meta }];
  if (seq) linkFiles(rows, startOfTurn, rows.length, seq);
  return rows;
}

export type DiffRequest = { seq?: number; path?: string };
type OpenDiff = (request: DiffRequest) => void;
const seconds = (ms: number) => t('blockSeconds', { seconds: (ms / 1000).toFixed(1) });

function Disclosure({ block }: { block: Extract<ContentBlock, { kind: 'thinking' | 'tool_call' }> }) {
  const [open, setOpen] = useState(false);
  const tool = block.kind === 'tool_call';
  return <details class="cmd-disclosure" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>
      <strong>{tool ? block.name : t('thinking')}</strong>
      {block.duration_ms != null && <small> · {seconds(block.duration_ms)}</small>}
      {tool && <>
        <span class="cmd-tool-state" data-status={block.status}>
          {t(block.status === 'ok' ? 'toolOk' : block.status === 'error' ? 'toolError' : 'running')}
        </span>
        {block.summary && <code>{block.summary}</code>}
        {block.truncated && <small>{t('shortOutput')}</small>}
      </>}
    </summary>
    {open && <pre tabIndex={0}>{tool ? block.output || t('noOutput') : block.text}</pre>}
  </details>;
}

function Metrics({ meta }: { meta: TurnMeta }) {
  const parts = [meta.model, meta.effort, meta.duration_ms != null && seconds(meta.duration_ms),
    meta.input_tokens != null && t('inputTokens', { n: meta.input_tokens }),
    meta.output_tokens != null && t('outputTokens', { n: meta.output_tokens })].filter(Boolean);
  return parts.length ? <small class="cmd-metrics">{parts.join(' · ')}</small> : null;
}

export function MessageBlocks({ message, streaming, openDiff, ...media }: MediaProps & {
  message: Message; streaming: boolean; openDiff?: OpenDiff;
}) {
  const { text, meta } = message;
  const blocks = message.blocks?.length ? completeBlocks(message) : undefined;
  return <>
    {blocks?.length ? blocks.map((block, i) => {
      switch (block.kind) {
        case 'text':
          return <ReplyReader key={i} text={block.text} streaming={streaming} embedded={blocks.length > 1} {...media}/>;
        case 'thinking':
        case 'tool_call':
          return <Disclosure key={i} block={block}/>;
        case 'file_change':
          return <button type="button" class="cmd-file-change" key={i} disabled={!openDiff}
            onClick={() => openDiff?.({ path: block.path, seq: meta?.checkpoint_seq })}>
            <strong>{block.status}</strong><code>{block.path}</code>
            {block.additions != null && <span>+{block.additions}</span>}
            {block.deletions != null && <span>-{block.deletions}</span>}
          </button>;
      }
    }) : text && <ReplyReader text={text} streaming={streaming} {...media}/>}
    {meta && <Metrics meta={meta}/>}
  </>;
}

export function DiffModal({ target, thread, workspace, root, request, close }: {
  target: AgentTarget; thread: string; workspace: string; root?: string; request: DiffRequest; close: () => void;
}) {
  const [patch, setPatch] = useState<Patch>();
  const [error, setError] = useState('');
  const { seq } = request;
  const prefix = (root ?? workspace).replaceAll('\\', '/') + '/';
  const name = request.path?.replaceAll('\\', '/');
  const path = name?.startsWith(prefix) ? name.slice(prefix.length) : name;
  useEffect(() => {
    const abort = new AbortController();
    const { signal } = abort;
    setError('');
    setPatch(undefined);
    const read = seq ? readCheckpointDiff(target, thread, seq, signal)
      : readGitDiff(target, { workspace_id: workspace, path, include_untracked: true }, signal);
    void read.then(value => { if (!signal.aborted) setPatch(value); })
      .catch(err => { if (!signal.aborted) setError(errorText(err)); });
    return () => abort.abort();
  }, [target, thread, workspace, path, seq]);
  const diff = path ? patch?.files.find(item => item.path === path || item.orig_path === path) : patch;
  return <Modal title={seq ? t('checkpointTitle', { seq }) : t('gitChanges')} close={close}>
    <div class="stack cmd-patch">
      {path && <code>{path}</code>}
      {error ? <Notice error>{error}</Notice> : !patch ? <p>{t('readingData')}</p> : <>
        {patch.truncated && <Notice>{t('shortPatch')}</Notice>}
        {diff?.redacted && <Notice>{t('hiddenPatch')}</Notice>}
        {diff?.binary && <Notice>{t('binaryPatch')}</Notice>}
        {diff?.diff ? <pre tabIndex={0}>{diff.diff}</pre> : !diff?.binary && !diff?.redacted && <p>{t('emptyPatch')}</p>}
      </>}
    </div>
  </Modal>;
}

export function TurnDiff({ target, thread, event, seq, running, revision, recovery, disabled, busy, run, openDiff, onLayout, onRestored }: {
  target: AgentTarget; thread: string; event?: Checkpoint; seq?: number; running: boolean; revision: number; recovery: number;
  disabled: boolean; busy: boolean; run: GitAction; openDiff: OpenDiff; onLayout: () => void;
  onRestored: () => Promise<void>;
}) {
  const [history, setHistory] = useState<Checkpoint[]>([]);
  const [selected, setSelected] = useState<number>();
  const [confirm, setConfirm] = useState<number>();
  const [error, setError] = useState('');
  const [saved, setSaved] = useState<number>();
  useEffect(() => {
    const abort = new AbortController();
    void readCheckpoints(target, thread, abort.signal).then(rows => {
      if (!abort.signal.aborted) setHistory(rows);
    }).catch(() => {}); // A legacy or non-Git thread has no checkpoint list.
    return () => abort.abort();
  }, [target, thread, recovery, event, saved, running, revision]);
  useEffect(() => { setSelected(undefined); }, [seq, running]);

  // Git deduplicates identical trees; checkpoint numbers are not turn numbers.
  const rows = event && !history.some(row => row.seq === event.seq) ? [event, ...history] : history;
  const current = rows.find(row => row.seq === selected) ?? rows.find(row => row.seq === seq) ?? rows[0];
  useEffect(onLayout, [current?.seq, saved]);
  if (!current) return null;

  function restore(seq: number) {
    return run(async () => {
      setError('');
      try {
        const result = await restoreCheckpoint(target, thread, seq);
        if (!result?.ok || result.seq !== seq || !result.pre_restore?.seq) throw new Error(t('restoreAck'));
        setHistory(rows => [result.pre_restore, ...rows]);
        setSaved(result.pre_restore.seq);
        setConfirm(undefined);
        await onRestored();
      } catch (err) {
        setSaved(err instanceof ApiError ? err.data?.pre_restore_seq : undefined);
        throw err;
      }
    }, setError);
  }

  return <>
    <div class="cmd-turn-diff">
      <select aria-label={t(current.seq === seq ? 'turnDiff' : 'snapshotHistory')} value={current.seq} disabled={busy} onChange={e => setSelected(Number(e.currentTarget.value))}>
        {rows.map(row => <option key={row.seq} value={row.seq}>
          {t(row.kind === 'pre_restore' ? 'snapshotGuard' : row.kind === 'before' ? 'snapshotBefore'
            : row.seq === seq ? 'turnDiff' : 'snapshotHistory')} #{row.seq}
        </option>)}
      </select>
      <span>{current.files_changed === 1 ? t('modifiedFile') : t('modifiedFiles', { count: current.files_changed })} · +{current.additions} -{current.deletions}</span>
      <button type="button" onClick={() => openDiff({ seq: current.seq })}>{t('viewDiff')}</button>
      <button type="button" disabled={disabled} onClick={() => { setError(''); setConfirm(current.seq); }}>{t('restoreSnapshot')}</button>
      {saved && <small role="status">{t('snapshotSaved', { seq: saved })}</small>}
    </div>
    {confirm && <Modal title={t('checkpointTitle', { seq: confirm })} close={() => setConfirm(undefined)} busy={busy}>
      <div class="stack">
        <p>{t('confirmRestore', { seq: confirm })}</p>
        {saved && error && <small>{t('snapshotSaved', { seq: saved })}</small>}
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={busy} onClick={() => setConfirm(undefined)}>{t('cancel')}</button>
          <button type="button" disabled={disabled || translationFailed('commander')} onClick={() => restore(confirm)}>{t('confirmSnapshot')}</button>
        </div>
      </div>
    </Modal>}
  </>;
}
