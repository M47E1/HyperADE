import { useEffect, useState } from 'preact/hooks';
import { createDesktopShortcut, isNative } from '../native';
import { useStore } from '../state';
import { agentDisplay, probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import './onboarding.css';

const steps = ['本机 Agent', '算力与配对', '桌面集成'];

export default function OnboardingModal({ open, onComplete, onAddCompute, onOpenPair }: {
  open: boolean; onComplete: () => void; onAddCompute: () => void; onOpenPair: () => void;
}) {
  const local = useStore(state => state.nodes.find(node => node.transport === 'loopback'));
  const [step, setStep] = useState(0);
  const [shortcut, setShortcut] = useState<{ ok: boolean; message: string }>();
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    if (!creating) return;
    const receive = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (typeof detail?.ok !== 'boolean' || typeof detail?.message !== 'string') return;
      setShortcut(detail);
      setCreating(false);
    };
    window.addEventListener('hyperade:shortcut', receive);
    const timeout = window.setTimeout(() => {
      setShortcut({ ok: false, message: '未收到桌面端确认，可稍后在设置中重试。' });
      setCreating(false);
    }, 5000);
    try { createDesktopShortcut(); }
    catch {
      setShortcut({ ok: false, message: '未能联系桌面端，可稍后在设置中重试。' });
      setCreating(false);
    }
    return () => {
      window.clearTimeout(timeout);
      window.removeEventListener('hyperade:shortcut', receive);
    };
  }, [creating]);

  if (!open) return null;

  const optional = (action: () => void) => { setStep(2); action(); };
  return <Modal title="欢迎使用 HyperADE" close={onComplete}>
    <div class="stack onboarding">
      <ol class="onboarding-steps" aria-label="向导进度">
        {steps.map((name, index) => <li key={name} aria-current={step === index ? 'step' : undefined}>
          {index + 1}. {name}
        </li>)}
      </ol>
      {step === 0 && <div class="stack">
        <h3>确认本机 Agent</h3>
        {local?.adapters.length ? <ul class="onboarding-agents">
          {local.adapters.map(agent => <li key={agent.id} class="row spread">
            <span>{agentDisplay(agent.id, agent.display_name)}</span>
            <span class="badge">{agent.probe_status ? probeLabel[agent.probe_status] : agent.online ? '在线' : '未就绪'}</span>
          </li>)}
        </ul> : <p>暂未检测到本机 Agent。可以先进入，稍后在「设置 → Agent 与 ACP」重新检测。</p>}
      </div>}
      {step === 1 && <div class="stack">
        <h3>按需添加算力或跨机配对</h3>
        <p>默认不添加任何算力槽位。现在可以直接下一步，也可稍后从顶栏「+ 添加」接入。</p>
        <div class="row wrap">
          <button type="button" onClick={() => optional(onAddCompute)}>添加算力槽位</button>
          <button type="button" onClick={() => optional(onOpenPair)}>跨机配对</button>
        </div>
      </div>}
      {step === 2 && <div class="stack">
        <h3>桌面集成</h3>
        {isNative() ? <>
          <p>可在桌面创建 HyperADE 快捷方式，方便下次打开。</p>
          <div><button type="button" disabled={creating || shortcut?.ok} onClick={() => {
            setShortcut(undefined); setCreating(true);
          }}>{creating ? '正在创建…' : '创建桌面快捷方式'}</button></div>
          {shortcut && <Notice error={!shortcut.ok}>{shortcut.message}</Notice>}
        </> : <p>当前为浏览器版本。可以收藏此页，或通过浏览器菜单将其添加到桌面；桌面版可直接创建快捷方式。</p>}
      </div>}
      <footer class="row spread wrap">
        <button type="button" onClick={onComplete}>跳过并直接进入</button>
        <div class="row wrap">
          {step > 0 && <button type="button" onClick={() => setStep(step - 1)}>上一步</button>}
          <button type="button" class="primary" onClick={step === 2 ? onComplete : () => setStep(step + 1)}>
            {step === 2 ? '完成并进入' : '下一步'}
          </button>
        </div>
      </footer>
    </div>
  </Modal>;
}
