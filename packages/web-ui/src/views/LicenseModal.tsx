import type { ComponentChildren } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { t } from '../i18n';
import { Modal, Notice } from '../ui';

export function isSafeHttpsUrl(raw: string): boolean {
  try {
    return new URL(raw.trim()).protocol === 'https:';
  } catch {
    return false;
  }
}

export function renderInlineMarkdown(text: string): ComponentChildren[] {
  const out: ComponentChildren[] = [];
  let cursor = 0;
  let key = 0;

  while (cursor < text.length) {
    const rest = text.slice(cursor);
    const match = rest.match(/(\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\(([^)\s]+)\))/);
    if (!match || match.index === undefined) {
      out.push(rest);
      break;
    }
    if (match.index > 0) out.push(rest.slice(0, match.index));
    const [full, , boldText, codeText, linkLabel, linkHref] = match;
    if (boldText !== undefined) {
      out.push(<strong key={`b${key++}`}>{renderInlineMarkdown(boldText)}</strong>);
    } else if (codeText !== undefined) {
      out.push(<code key={`c${key++}`}>{codeText}</code>);
    } else if (linkLabel !== undefined && linkHref !== undefined) {
      if (isSafeHttpsUrl(linkHref)) {
        out.push(<a key={`a${key++}`} href={linkHref.trim()} target="_blank" rel="noreferrer noopener">
          {renderInlineMarkdown(linkLabel)}
        </a>);
      } else {
        out.push(<span key={`s${key++}`}>{renderInlineMarkdown(linkLabel)}</span>);
      }
    }
    cursor += match.index + full.length;
  }
  return out;
}

type MdBlock =
  | { kind: 'h1' | 'h2' | 'h3'; text: string }
  | { kind: 'p'; text: string }
  | { kind: 'ul'; items: string[] }
  | { kind: 'table'; headers: string[]; rows: string[][] };

const tableSepRe = /^\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?$/;

function splitTableRow(line: string): string[] {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(cell => cell.trim());
}

export function parseMarkdownBlocks(source: string): MdBlock[] {
  const lines = source.replace(/\r\n?/g, '\n').split('\n');
  const blocks: MdBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i].trim();
    if (!line) {
      i += 1;
      continue;
    }
    if (line.startsWith('### ')) {
      blocks.push({ kind: 'h3', text: line.slice(4).trim() });
      i += 1;
      continue;
    }
    if (line.startsWith('## ')) {
      blocks.push({ kind: 'h2', text: line.slice(3).trim() });
      i += 1;
      continue;
    }
    if (line.startsWith('# ')) {
      blocks.push({ kind: 'h1', text: line.slice(2).trim() });
      i += 1;
      continue;
    }
    if (line.includes('|') && i + 1 < lines.length && tableSepRe.test(lines[i + 1].trim())) {
      const headers = splitTableRow(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      blocks.push({ kind: 'table', headers, rows });
      continue;
    }
    if (line.startsWith('- ')) {
      const items: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith('- ')) {
        items.push(lines[i].trim().slice(2).trim());
        i += 1;
      }
      blocks.push({ kind: 'ul', items });
      continue;
    }
    const para: string[] = [];
    while (i < lines.length) {
      const next = lines[i].trim();
      if (!next || next.startsWith('# ') || next.startsWith('## ') || next.startsWith('### ') || next.startsWith('- ')) break;
      if (next.includes('|') && i + 1 < lines.length && tableSepRe.test(lines[i + 1].trim())) break;
      para.push(next);
      i += 1;
    }
    if (para.length) blocks.push({ kind: 'p', text: para.join(' ') });
  }
  return blocks;
}

export function LicenseMarkdown({ markdown }: { markdown: string }) {
  const blocks = parseMarkdownBlocks(markdown);
  return <div class="license-body stack">
    {blocks.map((block, idx) => {
      if (block.kind === 'h1') return <h3 key={idx} class="license-h1">{renderInlineMarkdown(block.text)}</h3>;
      if (block.kind === 'h2') return <h4 key={idx} class="license-h2">{renderInlineMarkdown(block.text)}</h4>;
      if (block.kind === 'h3') return <h5 key={idx} class="license-h3">{renderInlineMarkdown(block.text)}</h5>;
      if (block.kind === 'ul') {
        return <ul key={idx} class="license-list">
          {block.items.map((item, j) => <li key={j}>{renderInlineMarkdown(item)}</li>)}
        </ul>;
      }
      if (block.kind === 'table') {
        return <div key={idx} class="license-table-wrap">
          <table class="license-table">
            <thead>
              <tr>{block.headers.map((head, j) => <th key={j}>{renderInlineMarkdown(head)}</th>)}</tr>
            </thead>
            <tbody>
              {block.rows.map((row, r) => <tr key={r}>
                {block.headers.map((_, c) => <td key={c}>{renderInlineMarkdown(row[c] ?? '')}</td>)}
              </tr>)}
            </tbody>
          </table>
        </div>;
      }
      return <p key={idx}>{renderInlineMarkdown(block.text)}</p>;
    })}
  </div>;
}

export default function LicenseModal({ close }: { close: () => void }) {
  const [markdown, setMarkdown] = useState<string>();
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    setMarkdown(undefined);
    setFailed(false);
    void fetch('/theme/sprites/LICENSE.md', { signal: abort.signal, credentials: 'same-origin' })
      .then(async res => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const text = new TextDecoder('utf-8').decode(await res.arrayBuffer());
        if (!abort.signal.aborted) setMarkdown(text);
      })
      .catch(() => {
        if (!abort.signal.aborted) setFailed(true);
      });
    return () => abort.abort();
  }, []);

  return <Modal title={t('license')} close={close}>
    {failed ? <Notice error>{t('licenseError')}</Notice>
      : markdown === undefined ? <p class="muted">{t('licenseLoading')}</p>
      : <LicenseMarkdown markdown={markdown}/>}
  </Modal>;
}
