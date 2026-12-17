import { useMemo, useState } from 'preact/hooks';
import { copyDropText, dropDownloadUrl } from '../dropApi';
import type { DropOutboxItem } from '../dropApi';
import { dropQrMatrix } from '../dropQr';
import { useLocale } from '../i18n';
import { t as tx } from '../i18n/drop';
import { Modal, Notice } from '../ui';

export default function DropShareQrModal({ node, item, close }: {
  node: string; item: DropOutboxItem; close: () => void;
}) {
  const locale = useLocale();
  const url = dropDownloadUrl(node, item.share_id);
  const [copied, setCopied] = useState<boolean>();
  const matrix = useMemo(() => dropQrMatrix(url), [url]);
  const size = (matrix?.length ?? 0) + 8; // Four white modules on every side, 12px at intrinsic size.
  const path = useMemo(() => matrix?.flatMap((row, y) => row.flatMap((dark, x) =>
    dark ? [`M${x + 4} ${y + 4}h1v1h-1z`] : [])).join(''), [matrix]);
  const local = /^(?:localhost|\[::1\]|127(?:\.\d{1,3}){3})$/i.test(location.hostname);
  return <Modal title={tx('drop.qrTitle')} close={close}>
    <div class="drop-exchange-stack drop-qr">
      <strong>{item.name}</strong>
      {matrix ? <svg role="img" aria-label={tx('drop.qrAlt')} viewBox={`0 0 ${size} ${size}`}
        width={size * 3} height={size * 3} shapeRendering="crispEdges">
        <rect width={size} height={size} fill="#fff"/>
        <path d={path} fill="#000"/>
      </svg> : <Notice>{tx('drop.qrTooLong')}</Notice>}
      <p class="muted">{tx('drop.shareExpires', { time: new Date(item.expires_at * 1000).toLocaleString(locale) })}</p>
      <Notice>{tx(local ? 'drop.qrLocalHint' : 'drop.qrAccessHint')}</Notice>
      <code>{url}</code>
      <button type="button" onClick={() => void copyDropText(url).then(setCopied)}>{tx('drop.copyDownload')}</button>
      {copied !== undefined && <Notice>{tx(copied ? 'drop.copied' : 'drop.manualCopy')}</Notice>}
    </div>
  </Modal>;
}
