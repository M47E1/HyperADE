export type AnsiSpan = {
  text: string;
  fg?: string;
  bg?: string;
  bold?: boolean;
  underline?: boolean;
  inverse?: boolean;
};
type Style = Omit<AnsiSpan, 'text'>;
type Mode = 'text' | 'escape' | 'intermediate' | 'csi' | 'string' | 'terminator';

const MAX_LINES = 2_000;
const MAX_COLUMNS = 4_096;
const MAX_ESCAPE = 4_096;
// Alternating SGR per cell must not turn scrollback into millions of DOM nodes.
const MAX_HISTORY_SPANS = 32_768;
const palette = [
  '#151821', '#ff777d', '#77dca0', '#edc876', '#7faaff', '#d696ed', '#65d3dd', '#d2d9e5',
  '#929db0', '#ff9ca0', '#9af5bb', '#ffe49a', '#a8c7ff', '#f3b5ff', '#9ff3fa', '#ffffff',
];
const channel = (value: number) => value ? 55 + value * 40 : 0;
for (let n = 0; n < 216; n++) {
  palette.push('rgb(' + [Math.floor(n / 36), Math.floor(n / 6) % 6, n % 6].map(channel).join(',') + ')');
}
for (let v = 8; v <= 238; v += 10) palette.push('rgb(' + [v, v, v].join(',') + ')');

function sgr(current: Style, params: string): Style {
  const codes = params.split(';').map(Number);
  let next = { ...current };
  for (let i = 0; i < codes.length; i++) {
    const code = codes[i];
    if (code === 0) next = {};
    else if (code === 1) next.bold = true;
    else if (code === 4) next.underline = true;
    else if (code === 7) next.inverse = true;
    else if (code === 22) delete next.bold;
    else if (code === 24) delete next.underline;
    else if (code === 27) delete next.inverse;
    else if (code === 39) delete next.fg;
    else if (code === 49) delete next.bg;
    else if (code >= 30 && code <= 37) next.fg = palette[code - 30];
    else if (code >= 90 && code <= 97) next.fg = palette[code - 90 + 8];
    else if (code >= 40 && code <= 47) next.bg = palette[code - 40];
    else if (code >= 100 && code <= 107) next.bg = palette[code - 100 + 8];
    else if (code === 38 || code === 48) {
      const format = codes[++i];
      if (format === 2) i += 3; // Skip unsupported RGB as a unit, not three attributes.
      else if (format === 5) {
        const color = palette[codes[++i]];
        if (color) next[code === 38 ? 'fg' : 'bg'] = color;
      } else break;
    }
  }
  return next;
}

export function createAnsiBuffer() {
  // Only the last line needs random access. Completed rows are immutable between snapshots.
  const lines: AnsiSpan[][] = [];
  const chars: string[] = [];
  const styles: Style[] = [];
  let style: Style = {};
  let column = 0;
  let first = 0;
  let historySpans = 0;
  let mode: Mode = 'text';
  let osc = false;
  let params = '';
  let length = 0;

  function spans() {
    const row: AnsiSpan[] = [];
    for (let start = 0; start < chars.length;) {
      let end = start + 1;
      while (end < chars.length && styles[end] === styles[start]) end++;
      row.push({ ...styles[start], text: chars.slice(start, end).join('') });
      start = end;
    }
    return row;
  }

  function truncate(at: number) {
    chars.length = styles.length = Math.min(at, chars.length);
  }

  function erase() {
    first += lines.length;
    lines.length = 0;
    historySpans = 0;
    truncate(0);
    column = 0;
  }

  function newline() {
    const line = spans();
    lines.push(line);
    historySpans += line.length;
    while (lines.length >= MAX_LINES || historySpans > MAX_HISTORY_SPANS) {
      historySpans -= lines.shift()!.length;
      first++;
    }
    truncate(0);
    column = 0;
  }

  function write(char: string) {
    if (column >= MAX_COLUMNS) return;
    while (chars.length < column) {
      chars.push(' ');
      styles.push(style);
    }
    chars[column] = char;
    styles[column++] = style;
  }

  function csi(final: string) {
    if (!/^[0-9;]*$/.test(params)) return;
    if (final === 'm') style = sgr(style, params);
    else if ((final === 'J' && ['', '0', '2', '3'].includes(params)) ||
             (final === 'H' && ['', '1;1'].includes(params))) erase();
    else if (final === 'K') {
      if (!params || params === '0') truncate(column);
      else if (params === '1') {
        chars.fill(' ', 0, column + 1);
        styles.fill(style, 0, column + 1);
      } else if (params === '2') truncate(0);
    } else if (final === 'C') column = Math.min(MAX_COLUMNS, column + (Number(params) || 1));
    else if (final === 'D') column = Math.max(0, column - (Number(params) || 1));
  }

  function begin(next: Mode, title = false) {
    mode = next;
    osc = title;
    length = 0;
    params = '';
  }

  function push(chunk: string) {
    for (const char of chunk) {
      if (mode === 'string' || mode === 'terminator') {
        // Never collect OSC/DCS/SOS/PM/APC payloads, even across a split ST.
        if (char === '\x9c' || (osc && char === '\x07') || (mode === 'terminator' && char === '\\')) begin('text');
        else {
          mode = char === '\x1b' ? 'terminator' : 'string';
          length++;
        }
      } else if (char === '\x1b') begin('escape');
      else if (char === '\x9b') begin('csi');
      else if ('\x90\x98\x9d\x9e\x9f'.includes(char)) begin('string', char === '\x9d');
      else if (mode === 'escape' || mode === 'intermediate') {
        if (mode === 'escape' && char === '[') begin('csi');
        else if (mode === 'escape' && ']PX^_'.includes(char)) begin('string', char === ']');
        else if (char >= ' ' && char <= '/') { mode = 'intermediate'; length++; }
        else begin('text');
      } else if (mode === 'csi') {
        if (char >= '@' && char <= '~') {
          if (length <= MAX_ESCAPE) csi(char);
          begin('text');
        } else if (char < ' ' || char > '?') begin('text');
        else if (++length <= MAX_ESCAPE) params += char;
      } else if (char === '\n') newline();
      else if (char === '\r') column = 0;
      else if (char === '\b') column = Math.max(0, column - 1);
      else if (char === '\t') column = Math.min(MAX_COLUMNS, column + 8 - column % 8);
      else if (char >= ' ' && (char < '\x7f' || char > '\x9f')) write(char);
    }
    // Discard the remainder of an oversized, unterminated control in this chunk.
    // A broken producer must not suppress subsequent chunks indefinitely.
    if (length > MAX_ESCAPE) begin(mode === 'terminator' ? 'escape' : 'text');
  }

  const snapshot = () => [...lines, spans()];
  return {
    push, snapshot, erase,
    get firstLine() { return first; },
    clear() { erase(); style = {}; begin('text'); },
    toPlainText: () => snapshot().map(line => line.map(span => span.text).join('')).join('\n'),
  };
}
