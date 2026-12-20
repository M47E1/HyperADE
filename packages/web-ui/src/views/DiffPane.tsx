import { memo } from 'preact/compat';
import { useMemo, useState } from 'preact/hooks';
import { LINE_PAGE, MAX_COMMENT_CHARS, lineLabel, parseUnified, splitDiff, type DiffComment, type DiffLine, type DiffRow, type Side } from '../diffParser';
import { t } from '../i18n';
import type { GitDiffFile } from '../types';

export type CommentDraft = { note: DiffComment; text: string; original?: DiffComment };
type Props = {
  file: GitDiffFile; split: boolean; comments: DiffComment[]; disabled: boolean;
  drafts: Map<string, CommentDraft>;
  change: (next: DiffComment[]) => void;
};

function DiffPane({ file, split, comments, drafts, disabled, change }: Props) {
  const [limit, setLimit] = useState(LINE_PAGE);
  const [draft, setDraft] = useState(() => drafts.get(file.path));
  const editing = draft?.original && !comments.includes(draft.original) ? undefined : draft?.note;
  const lines = useMemo(() => parseUnified(file.redacted || file.binary ? '' : file.diff), [file]);
  const rows = useMemo<DiffRow[]>(() => split ? splitDiff(lines) : lines.map(full => ({ full })), [lines, split]);
  const notes = comments.filter(note => note.path === file.path);
  const remaining = rows.length - limit;
  const busyHint = disabled ? t('cmdBusy') : undefined;
  const sideName = (side: Side) => t(side === 'old' ? 'diffOld' : 'diffNew');

  function edit(note?: DiffComment, text = note?.comment ?? '', original = note?.comment ? note : undefined) {
    const next = note && { note, text, original };
    if (next) drafts.set(file.path, next);
    else drafts.delete(file.path);
    setDraft(next);
  }

  function number(line: DiffLine, side: Side) {
    const n = line[side];
    if (n == null) return <span/>;
    const label = t('diffAnnotate', { side: sideName(side), line: n });
    return <button type="button" class="diff-number" disabled={disabled} title={busyHint ?? label} aria-label={label}
      onClick={event => {
        if (disabled) return;
        if (event?.shiftKey && editing?.side === side && draft) {
          if (n === editing.line) return;
          const start = Math.min(editing.line, n), endLine = Math.max(editing.endLine ?? editing.line, n);
          const snippet = lines.filter(l => l[side] != null && l[side] >= start && l[side] <= endLine)
            .map(l => l.text).join('\n').slice(0, 1024);
          edit({ ...editing, line: start, endLine, snippet }, draft.text, draft.original);
        } else edit(notes.find(note => note.side === side && note.line === n && note.snippet === line.text)
          ?? { path: file.path, line: n, side, snippet: line.text, comment: '' });
      }}>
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
      return line?.[note.side] === note.line && (note.endLine && note.endLine > note.line
        ? line.text.slice(0, 1024) === note.snippet.split('\n', 1)[0] : line.text === note.snippet);
    };
    return <div key={index}>
      {full ? cell(full) : <div class="diff-split">{cell(left, 'old')}{cell(right, 'new')}</div>}
      {notes.filter(matches).map(note => note !== draft?.original && <div class="diff-note row wrap" key={note.side + lineLabel(note)}>
        <small>{sideName(note.side)} {lineLabel(note)}</small><p>{note.comment}</p>
        <button type="button" disabled={disabled} title={busyHint} onClick={() => edit(note)}>{t('diffEdit')}</button>
        <button type="button" disabled={disabled} title={busyHint} onClick={() => change(comments.filter(item => item !== note))}>{t('diffDelete')}</button>
      </div>)}
      {editing && matches(editing) && <form class="diff-note row wrap" key={editing.side} onSubmit={event => {
        event.preventDefault();
        const comment = String(new FormData(event.currentTarget).get('comment') ?? '');
        if (disabled || comment.length > MAX_COMMENT_CHARS || !comment.trim()) return;
        const saved = { ...editing, comment: comment.trim() };
        change(draft?.original ? comments.map(item => item === draft.original ? saved : item) : [...comments, saved]);
        edit();
      }}>
        <textarea name="comment" rows={2} maxLength={MAX_COMMENT_CHARS} required autoFocus disabled={disabled} value={draft?.text}
          onInput={e => edit(editing, e.currentTarget.value, draft?.original)}
          aria-label={t('diffAnnotate', { side: sideName(editing.side), line: lineLabel(editing) })} placeholder={t('diffComment')}/>
        <small>{sideName(editing.side)} {lineLabel(editing)}</small>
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
