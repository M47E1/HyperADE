import { Modal } from '../ui';

export default function AddComputeModal({ close, onOpenColab, onLoadPlugin }: {
  close: () => void; onOpenColab: () => void; onLoadPlugin: () => void;
}) {
  return <Modal title="添加算力槽位" close={close}>
    <div class="stack">
      <p>接入 Colab 临时算力或加载本地算力插件。接入成功后才会出现算力卡片，不会创建空槽。</p>
      <div class="row wrap">
        <button class="primary" type="button" onClick={onOpenColab}>接入 Colab 临时算力</button>
        <button type="button" onClick={onLoadPlugin}>加载算力插件</button>
      </div>
    </div>
  </Modal>;
}
