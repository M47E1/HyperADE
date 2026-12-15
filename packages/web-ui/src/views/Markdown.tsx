import type { ComponentChildren } from 'preact';
import { useState } from 'preact/hooks';
import type { Artifact } from '../types';
import { Modal } from '../ui';

function artifactKind(url: string, node: string) {
  const match = /^\/api\/nodes\/([a-z0-9][a-z0-9_-]{0,31})\/artifacts\/(img|html|file)\/([a-z0-9][a-z0-9_-]{0,31})_[a-f0-9]{32}$/.exec(url);
  return match && match[1] === node && match[3] === node ? match[2] : undefined;
}

function safeExternal(url: string) {
  if (!/^https?:\/\//i.test(url) || /[\x00-\x20\x7f\\]/.test(url)) return undefined;
  try {
    const parsed = new URL(url);
    return parsed.origin !== location.origin && !parsed.username && !parsed.password ? parsed.href : undefined;
  } catch { return undefined; }
}

function ArtifactItem({ url, label, node, preview }: { url: string; label: string; node: string; preview: (url: string, label: string) => void }) {
  switch (artifactKind(url, node)) {
    case 'img': return <img class="artifact-image" src={url} alt={label} loading="lazy" decoding="async" referrerPolicy="no-referrer"/>;
    case 'html': return <button type="button" class="artifact-link" onClick={() => preview(url, label)}>预览 HTML · {label}</button>;
    case 'file': return <a class="artifact-link" href={url} download referrerPolicy="no-referrer">下载 · {label}</a>;
    default: return <>{label}</>;
  }
}

const inline = /`([^`\n]+)`|(!?)\[([^\]\n]{0,400})\]\(([^\s()]{1,2048})\)/g;
function formatInline(text: string, node: string, preview: (url: string, label: string) => void): ComponentChildren[] {
  const out: ComponentChildren[] = [];
  let end = 0;
  for (const match of text.matchAll(inline)) {
    const offset = match.index;
    if (offset > end) out.push(text.slice(end, offset));
    end = offset + match[0].length;
    const [, code, image, label, url] = match;
    if (code) out.push(<code key={offset}>{code}</code>);
    else if (artifactKind(url, node)) out.push(<ArtifactItem key={offset} url={url} label={label || '生成的工件'} node={node} preview={preview}/>);
    else {
      const href = image ? undefined : safeExternal(url);
      out.push(href ? <a key={offset} href={href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{label || '外部链接'}</a> : label || match[0]);
    }
  }
  out.push(text.slice(end));
  return out;
}

export type Preview = { url: string; title: string };
export function Markdown({ text, node, preview }: { text: string; node: string; preview: (url: string, label: string) => void }) {
  const blocks: ComponentChildren[] = [];
  let lines: string[] = [];
  let fence = 0;
  let language = '';
  function flush() {
    if (lines.length || fence) {
      const value = lines.join('\n');
      blocks.push(fence ? <pre key={blocks.length} aria-label={language ? `代码：${language}` : '代码'}><code>{value}</code></pre>
        : <div key={blocks.length} class="prose-line">{formatInline(value, node, preview)}</div>);
    }
    lines = [];
  }
  for (const line of text.split(/\r?\n/)) {
    const marker = /^\s*(`{3,})([\w+-]*)\s*$/.exec(line);
    if (!fence && marker) { flush(); fence = marker[1].length; language = marker[2]; }
    else if (fence && marker && marker[1].length >= fence && !marker[2]) { flush(); fence = 0; }
    else lines.push(line);
  }
  flush();
  return <div class="markdown">{blocks}</div>;
}

export function Artifacts({ artifacts, node, preview }: { artifacts: Artifact[]; node: string; preview: (url: string, label: string) => void }) {
  const allowed = artifacts.filter(item => typeof item.url === 'string' && artifactKind(item.url, node));
  return allowed.length ? <div class="row wrap artifact-list">
    {allowed.map(item => <ArtifactItem key={item.url} url={item.url} label={item.name || '生成的工件'} node={node} preview={preview}/>)}
  </div> : null;
}

export function useArtifactPreview(node: string) {
  const [item, setItem] = useState<Preview>();
  const open = (url: string, title: string) => { if (artifactKind(url, node) === 'html') setItem({ url, title }); };
  const modal = item && artifactKind(item.url, node) === 'html' ? <Modal title={item.title} close={() => setItem(undefined)}>
    <iframe class="artifact-frame" title={item.title} src={item.url} sandbox="allow-scripts" referrerPolicy="no-referrer"/>
  </Modal> : null;
  return { open, modal };
}
