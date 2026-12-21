import { t } from './i18n';
import { backdropClick, backdropDown, useDialog } from './ui';
import { useCallback, useEffect, useState } from 'preact/hooks';
import type { Artifact } from './types';
import { FileText } from './openIcons';
import { X } from './icons';

export function artifactKind(url: string, node: string) {
  const match = /^\/api\/nodes\/([a-z0-9][a-z0-9_-]{0,31})\/artifacts\/(img|html|file)\/([a-z0-9][a-z0-9_-]{0,31})_[a-f0-9]{32}$/.exec(url);
  return match && match[1] === node && match[3] === node ? match[2] : undefined;
}

export function ArtifactItem({ url, label, node, preview }: { url: string; label: string; node: string; preview: (url: string, label: string) => void }) {
  switch (artifactKind(url, node)) {
    case 'img': return <img class="artifact-image reply-image" src={url} alt={label} loading="lazy" decoding="async" referrerPolicy="no-referrer"/>;
    case 'html': return <button type="button" class="reply-asset-card" onClick={() => preview(url, label)}><FileText size={17}/><span>{t('previewHtml')} {label}</span></button>;
    case 'file': return <a class="reply-asset-card" href={url} download referrerPolicy="no-referrer"><FileText size={17}/><span>{t('downloadFile')} {label}</span></a>;
    default: return <>{label}</>;
  }
}

export function Artifacts({ artifacts, node, preview }: { artifacts: Artifact[]; node: string; preview: (url: string, label: string) => void }) {
  const allowed = artifacts.filter(item => typeof item.url === 'string' && artifactKind(item.url, node));
  return allowed.length ? <div class="row wrap">
    {allowed.map(item => <ArtifactItem key={item.url} url={item.url} label={item.name || t('artifacts')} node={node} preview={preview}/>)}
  </div> : null;
}

function ArtifactDialog({url,title,close}:{url:string;title:string;close:()=>void}) {
  const ref = useDialog();
  useEffect(() => {
    const dialog = ref.current!;
    // Opaque sandbox frames don't bubble keyboard events into the parent.
    const exit = (event: MessageEvent) => {
      if (event.source && event.source === dialog.querySelector('iframe')?.contentWindow && event.data === 'preview:close') close();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || !dialog.open) return;
      event.preventDefault();
      close();
    };
    window.addEventListener('keydown', escape);
    window.addEventListener('message', exit);
    return () => {
      window.removeEventListener('keydown', escape);
      window.removeEventListener('message', exit);
    };
  }, [close]);
  return <dialog ref={ref} class="reply-dialog" aria-label={title} aria-describedby="preview-exit"
    onPointerDown={backdropDown} onClick={e => { if (backdropClick(e)) close(); }}
    onCancel={event => { event.preventDefault(); close(); }}>
    <div class="reply-dialog-shell"><header tabIndex={-1}><strong>{title}</strong>
      <a class="reply-action" href={url} download referrerPolicy="no-referrer">{t('download')}</a>
      <button class="reply-action" type="button" autoFocus aria-keyshortcuts="Escape" onClick={close} aria-label={t('closePreview')}><X size={16}/></button>
      <small id="preview-exit" class="muted">{t('previewExitHint')}</small>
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
  const close = useCallback(() => setItem(undefined), []);
  const modal = item && artifactKind(item.url, node) === 'html'
    ? <ArtifactDialog url={item.url} title={item.title} close={close}/> : null;
  return { open, close, modal };
}
