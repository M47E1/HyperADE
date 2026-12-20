export type Side = 'old' | 'new';
export type DiffComment = { path: string; line: number; endLine?: number; side: Side; snippet: string; comment: string };
export type DiffLine = {
  kind: 'meta' | 'hunk' | 'context' | 'add' | 'delete';
  text: string;
  old?: number;
  new?: number;
  noNewline?: string;
};
export type DiffRow = { left?: DiffLine; right?: DiffLine; full?: DiffLine };
export const LINE_PAGE = 400;
export const MAX_COMMENT_CHARS = 2000;

export function parseUnified(patch: string): DiffLine[] {
  const lines = patch.split(/\r?\n/);
  if (lines.at(-1) === '') lines.pop();
  let old = 0, next = 0, oldEnd = 0, newEnd = 0;
  return lines.map(text => {
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(text);
    if (hunk) {
      old = Number(hunk[1]);
      next = Number(hunk[3]);
      oldEnd = old + Number(hunk[2] ?? 1);
      newEnd = next + Number(hunk[4] ?? 1);
      return { kind: 'hunk', text };
    }
    // Only consume prefixes inside a hunk. A changed source line can itself start with ++ or --.
    if (text[0] === '-' && old < oldEnd) return { kind: 'delete', old: old++, text: text.slice(1) };
    if (text[0] === '+' && next < newEnd) return { kind: 'add', new: next++, text: text.slice(1) };
    if ((text[0] === ' ' || text === '') && old < oldEnd && next < newEnd)
      return { kind: 'context', old: old++, new: next++, text: text.slice(1) };
    return { kind: 'meta', text };
  });
}

export function splitDiff(lines: DiffLine[]): DiffRow[] {
  const rows: DiffRow[] = [];
  let pair = 0;
  for (let i = 0; i < lines.length; i++) {
    let line = lines[i];
    const marker = lines[i + 1];
    if ((line.old != null || line.new != null) && marker?.kind === 'meta' && marker.text === '\\ No newline at end of file') {
      line = { ...line, noNewline: marker.text };
      i++;
    }
    if (line.kind === 'delete') rows.push({ left: line });
    else if (line.kind === 'add') {
      if (pair < rows.length) rows[pair].right = line;
      else rows.push({ right: line });
      pair++;
    } else {
      rows.push(line.kind === 'context' ? { left: line, right: line } : { full: line });
      pair = rows.length;
    }
  }
  return rows;
}

export function lineLabel({ line, endLine }: DiffComment) {
  return endLine != null && endLine > line ? line + '-' + endLine : String(line);
}

export function commentsMarkdown(comments: DiffComment[], head?: string | null) {
  const prefix = head ? 'Review on `' + head.slice(0, 7) + '`\n\n' : '';
  return prefix + comments.map(note => {
    const { path, line, endLine, side, comment } = note;
    const snippet = endLine != null && endLine > line
      ? note.snippet.slice(0, 1024).replaceAll('\n', '\n>     ') : note.snippet;
    const fence = '`'.repeat(1 + (path.match(/`+/g) ?? []).reduce((max, s) => Math.max(max, s.length), 0));
    return `### ${fence}${path}:${lineLabel(note)}${fence} (${side})\n\n>     ${snippet}\n\n${comment}`;
  }).join('\n\n');
}

export function loadDiffComments(key: string): DiffComment[] {
  try {
    const rows = JSON.parse(sessionStorage.getItem(key) ?? '[]');
    if (Array.isArray(rows)) return rows.filter(row =>
      typeof row?.path === 'string' && row.path && (row.side === 'new' || row.side === 'old') &&
      Number.isSafeInteger(row.line) && row.line > 0 &&
      (row.endLine === undefined || (Number.isSafeInteger(row.endLine) && row.endLine >= row.line)) &&
      typeof row.snippet === 'string' && typeof row.comment === 'string' && row.comment.trim());
  } catch { /* Storage may be unavailable or malformed. */ }
  return [];
}

export function saveDiffComments(key: string, comments: DiffComment[]) {
  try {
    if (comments.length) sessionStorage.setItem(key, JSON.stringify(comments));
    else sessionStorage.removeItem(key);
  } catch { /* Keep the in-memory review. */ }
}
