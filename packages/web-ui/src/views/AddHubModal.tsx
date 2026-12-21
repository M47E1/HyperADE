import { t } from '../i18n';
import { Modal } from '../ui';
import './addHubModal.css';

export interface AddHubProps {
  close: () => void;
  onOpenPair: () => void;
  onOpenQr: () => void;
  onOpenSsh: () => void;
  onOpenColab: () => void;
  onAddCompute: () => void;
  onAddPeripheral: () => void;
}

export default function AddHubModal({
  close, onOpenPair, onOpenQr, onOpenSsh, onOpenColab, onAddCompute, onAddPeripheral,
}: AddHubProps) {
  return <Modal title={t('addHubTitle')} close={close}>
    <div class="add-hub-grid">
      <section class="add-hub-card">
        <h3>{t('addHubDeviceTitle')}</h3>
        <p class="muted">{t('addHubDeviceDesc')}</p>
        <div class="row wrap add-hub-actions">
          <button type="button" class="primary" onClick={onOpenPair}>{t('pairHosts')}</button>
          <button type="button" onClick={onOpenQr}>{t('addHubMobileQr')}</button>
        </div>
      </section>
      <section class="add-hub-card">
        <h3>{t('addHubComputeTitle')}</h3>
        <p class="muted">{t('addHubComputeDesc')}</p>
        <div class="row wrap add-hub-actions">
          <button type="button" onClick={onOpenSsh}>{t('addHubSshBtn')}</button>
          <button type="button" onClick={onOpenColab}>{t('addHubColabBtn')}</button>
          <button type="button" onClick={onAddCompute}>{t('addHubLocalCompute')}</button>
        </div>
      </section>
      <section class="add-hub-card">
        <h3>{t('addHubExtTitle')}</h3>
        <p class="muted">{t('addHubExtDesc')}</p>
        <div class="row wrap add-hub-actions">
          <button type="button" onClick={onAddPeripheral}>{t('addHubOpenExt')}</button>
        </div>
      </section>
    </div>
  </Modal>;
}
