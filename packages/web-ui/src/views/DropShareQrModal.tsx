import { useMemo } from 'preact/hooks';
import { dropQr } from '../dropQr';
import { t } from '../i18n';
import { dropShareUrl } from '../routeApi';
import { Modal, Notice } from '../ui';

export default function DropShareQrModal({ node, id, close }: { node: string; id: string; close: () => void }) {
  const url = dropShareUrl(node, id);
  const qr = useMemo(() => dropQr(url), [url]);
  return <Modal title={t('dropQrTitle')} close={close}>
    <div class="stack drop-share-qr">
      {qr ? <svg role="img" aria-label={t('dropQrTitle')} viewBox={`0 0 ${qr.size} ${qr.size}`}
        width={qr.size * 5} shape-rendering="crispEdges">
        <rect width="100%" height="100%" fill="#fff"/>
        <path d={qr.path} fill="#000"/>
      </svg> : <Notice>{t('dropQrTooLong')}</Notice>}
      <input aria-label={t('dropLink')} readOnly value={url} onFocus={e => e.currentTarget.select()}/>
      <p class="muted">{t('dropQrHint')}</p>
    </div>
  </Modal>;
}
