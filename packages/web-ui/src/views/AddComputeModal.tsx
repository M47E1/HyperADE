import { t as tx, useScope } from '../i18n/modals';
import { Modal } from '../ui';

export default function AddComputeModal({ close, onOpenColab, onLoadPlugin }: {
  close: () => void; onOpenColab: () => void; onLoadPlugin: () => void;
}) {
  useScope();
  return <Modal title={tx('onboard.addCompute')} close={close}>
    <div class="stack">
      <p>{tx('compute.addDesc')}</p>
      <div class="row wrap">
        <button class="primary" type="button" onClick={onOpenColab}>{tx('compute.connectColab')}</button>
        <button type="button" onClick={onLoadPlugin}>{tx('compute.loadPlugin')}</button>
      </div>
    </div>
  </Modal>;
}
