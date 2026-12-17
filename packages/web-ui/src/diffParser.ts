export const LINE_PAGE = 400;

export type DiffLine = {
  type: 'context' | 'add' | 'del' | 'meta';
  text: string;
  oldLine?: number;
  newLine?: number;
};
export type SplitRow = { old?: DiffLine; new?: DiffLine; meta?: DiffLine };

export function parseDiff(patch: string) {
  const raw = patch.split('\n');
  if (raw.at(-1) === '') raw.pop();
  const guarded = raw.length > 2000 || raw.some(line => line.length > 4096);
  const lines: DiffLine[] = [];
  const hunks: { header: string; lines: DiffLine[] }[] = [];
  let old = 0, next = 0, oldLeft = 0, newLeft = 0;
  for (const text of raw) {
    const header = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(text);
    let line: DiffLine = { type: 'meta', text };
    if (header) {
      old = Number(header[1]);
      oldLeft = Number(header[2] ?? 1);
      next = Number(header[3]);
      newLeft = Number(header[4] ?? 1);
      hunks.push({ header: text, lines: [] });
    } else if (text[0] === ' ' && oldLeft > 0 && newLeft > 0) {
      line = { type: 'context', text: text.slice(1), oldLine: old++, newLine: next++ };
      oldLeft--; newLeft--;
    } else if (text[0] === '-' && oldLeft > 0) {
      line = { type: 'del', text: text.slice(1), oldLine: old++ };
      oldLeft--;
    } else if (text[0] === '+' && newLeft > 0) {
      line = { type: 'add', text: text.slice(1), newLine: next++ };
      newLeft--;
    }
    if (line.type !== 'meta') hunks.at(-1)?.lines.push(line);
    lines.push(line);
  }
  return { lines, hunks, guarded };
}

export function splitDiff(lines: DiffLine[]): SplitRow[] {
  const rows: SplitRow[] = [];
  let removed: DiffLine[] = [], added: DiffLine[] = [], markers: DiffLine[] = [];
  function flush() {
    for (let i = 0; i < Math.max(removed.length, added.length); i++) rows.push({ old: removed[i], new: added[i] });
    for (const meta of markers) rows.push({ meta });
    removed = []; added = []; markers = [];
  }
  for (const line of lines) {
    if (line.type === 'del') removed.push(line);
    else if (line.type === 'add') added.push(line);
    else if (line.type === 'meta' && line.text.startsWith('\\ ') && (added.length || removed.length)) markers.push(line);
    else {
      flush();
      rows.push(line.type === 'context' ? { old: line, new: line } : { meta: line });
    }
  }
  flush();
  return rows;
}

export type LiveDiffScope = 'all' | 'staged' | 'unstaged';
export type ReviewScope = LiveDiffScope | 'checkpoint';
export type ReviewComment = { id: string; scope: ReviewScope; path: string; line: number; side: 'old' | 'new'; snippet: string; comment: string };

const backticks = (value: string, minimum: number) => '`'.repeat(Math.max(minimum, ...Array.from(value.matchAll(/`+/g), match => match[0].length + 1)));
export function reviewMarkdown(comments: ReviewComment[], heading: string, scopeLabel?: (scope: ReviewScope) => string) {
  const mixed = new Set(comments.map(comment => comment.scope)).size > 1;
  return [`### ${heading}`, ...comments.map(({ scope, path, line, snippet, comment }) => {
    const anchor = `${path.replace(/[\r\n]/g, ' ')}#L${line}`;
    const ticks = backticks(anchor, 1);
    const label = anchor.startsWith('`') ? ` ${anchor} ` : anchor;
    const scopeTag = mixed && scopeLabel ? ` [${scopeLabel(scope)}]` : '';
    const item = `- ${ticks}${label}${ticks}${scopeTag}: ${comment.replace(/\r?\n/g, '\n  ')}`;
    const rows = snippet.split('\n');
    if (!snippet.trim() || rows.length > 8) return item;
    const fence = backticks(snippet, 3);
    return `${item}\n  ${fence}\n${rows.map(row => '  ' + row).join('\n')}\n  ${fence}`;
  })].join('\n');
}
