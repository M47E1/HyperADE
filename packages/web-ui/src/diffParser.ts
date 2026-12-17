export type Side = 'old' | 'new';
export type DiffComment = { path: string; line: number; side: Side; snippet: string; comment: string };
export type DiffLine = {
  kind: 'meta' | 'hunk' | 'context' | 'add' | 'delete';
  text: string;
  old?: number;
  new?: number;
  noNewline?: string;
};
export type DiffRow = { left?: DiffLine; right?: DiffLine; full?: DiffLine };
export const LINE_PAGE = 400;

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

export function commentsMarkdown(comments: DiffComment[]) {
  return comments.map(({ path, line, side, snippet, comment }) => {
    const fence = '`'.repeat(1 + Math.max(0, ...Array.from(path.matchAll(/`+/g), m => m[0].length)));
    return `### ${fence}${path}:${line}${fence} (${side})\n\n>     ${snippet}\n\n${comment}`;
  }).join('\n\n');
}
