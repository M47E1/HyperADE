import { t as tx } from './i18n/commander';
import { useCallback, useEffect, useRef, useState } from 'preact/hooks';
import type { Artifact } from './types';
import { FileText } from './IconsExtra';
import { X } from './icons';

export function artifactKind(url: string, node: string) {
  const match = /^\/api\/nodes\/([a-z0-9][a-z0-9_-]{0,31})\/artifacts\/(img|html|file)\/([a-z0-9][a-z0-9_-]{0,31})_[a-f0-9]{32}$/.exec(url);
  return match && match[1] === node && match[3] === node ? match[2] : undefined;
}

export function ArtifactItem({ url, label, node, preview }: { url: string; label: string; node: string; preview: (url: string, label: string) => void }) {
  switch (artifactKind(url, node)) {
    case 'img': return <img class="artifact-image reply-image" src={url} alt={label} loading="lazy" decoding="async" referrerPolicy="no-referrer"/>;
    case 'html': return <button type="button" class="reply-asset-card" onClick={() => preview(url, label)}><FileText size={17}/><span>{tx('reply.previewHtml', { label })}</span></button>;
    case 'file': return <a class="reply-asset-card" href={url} download referrerPolicy="no-referrer"><FileText size={17}/><span>{tx('reply.downloadFile', { label })}</span></a>;
    default: return <>{label}</>;
  }
}

export function Artifacts({ artifacts, node, preview }: { artifacts: Artifact[]; node: string; preview: (url: string, label: string) => void }) {
  const allowed = artifacts.filter(item => typeof item.url === 'string' && artifactKind(item.url, node));
  return allowed.length ? <div class="row wrap">
    {allowed.map(item => <ArtifactItem key={item.url} url={item.url} label={item.name || tx('reply.generatedArtifact')} node={node} preview={preview}/>)}
  </div> : null;
}

function ArtifactDialog({url,title,close}:{url:string;title:string;close:()=>void}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    const trigger = document.activeElement;
    dialog?.showModal();
    return () => {
      dialog?.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, []);
  return <dialog ref={ref} class="reply-dialog" aria-label={title}
    onCancel={event => { event.preventDefault(); close(); }}>
    <div class="reply-dialog-shell"><header><strong>{title}</strong>
      <a class="reply-action" href={url} download referrerPolicy="no-referrer">{tx('reply.download')}</a>
      <button class="reply-action" type="button" onClick={close} aria-label={tx('reply.closePreview')}><X size={16}/></button>
    </header>
    <iframe class="artifact-frame" title={title} src={url} sandbox="allow-scripts" referrerPolicy="no-referrer"/>
    </div>
  </dialog>;
}

export function useArtifactPreview(node: string) {
  const [item, setItem] = useState<{ url: string; title: string }>();
  const open = useCallback((url: string, title: string) => {
    if (artifactKind(url, node) === 'html') setItem({ url, title });
  }, [node]);
  const modal = item && artifactKind(item.url, node) === 'html'
    ? <ArtifactDialog url={item.url} title={item.title} close={() => setItem(undefined)}/> : null;
  return { open, modal };
}
