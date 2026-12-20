import { t } from '../i18n';
import { Modal } from '../ui';

export default function AddComputeModal({ close, onOpenColab, onLoadPlugin }: {
  close: () => void; onOpenColab: () => void; onLoadPlugin: () => void;
}) {
  return <Modal title={t('addCompute')} close={close}>
    <div class="stack">
      <p>{t('computeHint')}</p>
      <div class="row wrap compute-actions">
        <button class="primary" type="button" onClick={onOpenColab}>{t('addColab')}</button>
        <button type="button" onClick={onLoadPlugin}>{t('loadCompute')}</button>
      </div>
    </div>
  </Modal>;
}
