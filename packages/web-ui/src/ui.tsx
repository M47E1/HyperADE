import { t } from './i18n';
import { themeAsset } from './uiCore';
export { Notice, themeAsset } from './uiCore';
import type { ComponentChildren } from 'preact';
import { useEffect, useId, useRef, useState } from 'preact/hooks';
import { ChipIcon, CloseIcon } from './openIcons';

export function PageHeading({ index, title, children }: { index: string; title: string; children?: ComponentChildren }) {
  return <header class="page-heading"><span class="eyebrow">{t('brand')} {index}</span><h1>{title}</h1><p>{children}</p></header>;
}

export function Modal({ title, close, busy = false, children }: {
  title: string; close: () => void; busy?: boolean; children: ComponentChildren;
}) {
  const headingId = useId();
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
  return <dialog ref={ref} aria-labelledby={headingId} onCancel={event => { event.preventDefault(); if (!busy) close(); }}>
    <header class="row spread dialog-heading">
      <h2 id={headingId}>{title}</h2>
      <button type="button" class="icon-button" aria-label={t('close')} disabled={busy} onClick={close}><CloseIcon/></button>
    </header>
    {children}
  </dialog>;
}

function CustomIcon({ url }: { url: string }) {
  const [failed, setFailed] = useState(false);
  return failed ? <ChipIcon/> : <img alt="" class="node-image" src={url} onError={() => setFailed(true)}/>;
}

export function NodeIcon({ src }: { src?: string }) {
  const url = themeAsset(src);
  return <span class="node-icon">{url ? <CustomIcon key={url} url={url}/> : <ChipIcon/>}</span>;
}
