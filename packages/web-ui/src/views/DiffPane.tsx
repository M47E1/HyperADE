import { memo } from 'preact/compat';
import { useMemo, useState } from 'preact/hooks';
import { LINE_PAGE, parseUnified, splitDiff, type DiffComment, type DiffLine, type DiffRow, type Side } from '../diffParser';
import { t } from '../i18n';
import type { GitDiffFile } from '../types';

export type CommentDraft = { note: DiffComment; text: string };
type Props = {
  file: GitDiffFile; split: boolean; comments: DiffComment[]; disabled: boolean;
  drafts: Map<string, CommentDraft>;
  change: (next: DiffComment[]) => void;
};

function DiffPane({ file, split, comments, drafts, disabled, change }: Props) {
  const [limit, setLimit] = useState(LINE_PAGE);
  const [draft, setDraft] = useState(() => drafts.get(file.path));
  const editing = draft?.note.comment && !comments.includes(draft.note) ? undefined : draft?.note;
  const lines = useMemo(() => parseUnified(file.redacted || file.binary ? '' : file.diff), [file]);
  const rows = useMemo<DiffRow[]>(() => split ? splitDiff(lines) : lines.map(full => ({ full })), [lines, split]);
  const notes = comments.filter(note => note.path === file.path);
  const remaining = rows.length - limit;
  const busyHint = disabled ? t('cmdBusy') : undefined;
  const sideName = (side: Side) => t(side === 'old' ? 'diffOld' : 'diffNew');

  function edit(note?: DiffComment, text = note?.comment ?? '') {
    const next = note && { note, text };
    if (next) drafts.set(file.path, next);
    else drafts.delete(file.path);
    setDraft(next);
  }

  function number(line: DiffLine, side: Side) {
    const n = line[side];
    if (n == null) return <span/>;
    const label = t('diffAnnotate', { side: sideName(side), line: n });
    return <button type="button" class="diff-number" disabled={disabled} title={busyHint ?? label} aria-label={label}
      onClick={() => !disabled && edit(notes.find(note => note.side === side && note.line === n && note.snippet === line.text)
        ?? { path: file.path, line: n, side, snippet: line.text, comment: '' })}>
      <b aria-hidden="true" style={{ color: 'var(--accent)', marginInlineEnd: 3 }}>+</b>{n}
    </button>;
  }

  function cell(line?: DiffLine, side?: Side) {
    if (!line) return <div/>;
    const mark = line.kind === 'add' ? '+' : line.kind === 'delete' ? '-' : ' ';
    return <div class="diff-cell" data-kind={line.kind}>
      {side !== 'new' && number(line, 'old')}
      {side !== 'old' && number(line, 'new')}
      <code>{mark}{line.text}{line.noNewline && '\n' + line.noNewline}</code>
    </div>;
  }

  function row({ full, left, right }: DiffRow, index: number) {
    if (full && (full.kind === 'meta' || full.kind === 'hunk'))
      return <div key={index} class="diff-meta" data-kind={full.kind}>{full.text}</div>;
    const matches = (note: DiffComment) => {
      const line = full ?? (note.side === 'old' ? left : right);
      return line?.[note.side] === note.line && line.text === note.snippet;
    };
    return <div key={index}>
      {full ? cell(full) : <div class="diff-split">{cell(left, 'old')}{cell(right, 'new')}</div>}
      {notes.filter(matches).map(note => note !== editing && <div class="diff-note row wrap" key={note.side}>
        <small>{sideName(note.side)} {note.line}</small><p>{note.comment}</p>
        <button type="button" disabled={disabled} title={busyHint} onClick={() => edit(note)}>{t('diffEdit')}</button>
        <button type="button" disabled={disabled} title={busyHint} onClick={() => change(comments.filter(item => item !== note))}>{t('diffDelete')}</button>
      </div>)}
      {editing && matches(editing) && <form class="diff-note row wrap" key={editing.side} onSubmit={event => {
        event.preventDefault();
        const comment = String(new FormData(event.currentTarget).get('comment') ?? '').trim();
        if (!comment || disabled) return;
        const saved = { ...editing, comment };
        change(comments.includes(editing) ? comments.map(item => item === editing ? saved : item) : [...comments, saved]);
        edit();
      }}>
        <textarea name="comment" rows={2} required autoFocus disabled={disabled} value={draft?.text}
          onInput={e => edit(editing, e.currentTarget.value)}
          aria-label={t('diffAnnotate', { side: sideName(editing.side), line: editing.line })} placeholder={t('diffComment')}/>
        <small>{sideName(editing.side)} {editing.line}</small>
        <button type="submit" class="primary" disabled={disabled} title={busyHint}>{t('diffSave')}</button>
        <button type="button" onClick={() => edit()}>{t('cancel')}</button>
      </form>}
    </div>;
  }

  return <section class="diff-file">
    <div class="row wrap">
      <strong>{file.path}</strong>
      <span class="badge good">+{file.additions}</span>
      <span class="badge danger">-{file.deletions}</span>
      {file.redacted && <span class="badge warning">{t('redacted')}</span>}
      {file.binary && <span class="badge">{t('binary')}</span>}
      {file.truncated && <span class="badge warning">{t('truncated')}</span>}
    </div>
    <div class="diff-lines">{rows.slice(0, limit).map(row)}</div>
    {remaining > 0 && <div class="row spread wrap">
      <small>{t('shownLines', { shown: limit, total: rows.length })}</small>
      <button type="button" onClick={() => setLimit(limit + LINE_PAGE)}>
        {t('moreLines', { count: Math.min(remaining, LINE_PAGE) })}
      </button>
    </div>}
  </section>;
}

export default memo(DiffPane);
