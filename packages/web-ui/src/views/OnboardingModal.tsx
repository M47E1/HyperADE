import { t } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import { createDesktopShortcut, isNative } from '../native';
import { availableLocalAgents } from '../onboarding';
import { useStore } from '../state';
import { agentDisplay, probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import { ThemeSwitches, type SwitchProps } from './TopbarTools';
import './onboarding.css';

export default function OnboardingModal({ open, onComplete, onAddCompute, onOpenPair, disabled, chooseTheme }: SwitchProps & {
  open: boolean; onComplete: () => void; onAddCompute: () => void; onOpenPair: () => void;
}) {
  const steps = [t('localAgents'), t('computePair'), t('integration')];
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
      setShortcut({ ok: false, message: t('noConfirmation') });
      setCreating(false);
    }, 5000);
    try { createDesktopShortcut(); }
    catch {
      setShortcut({ ok: false, message: t('noDesktop') });
      setCreating(false);
    }
    return () => {
      window.clearTimeout(timeout);
      window.removeEventListener('hyperade:shortcut', receive);
    };
  }, [creating]);

  if (!open) return null;

  const agents = availableLocalAgents(local);
  const optional = (action: () => void) => { setStep(2); action(); };
  return <Modal title={t('welcome')} close={onComplete}>
    <div class="stack onboarding">
      <ol class="onboarding-steps" aria-label={t('steps')}>
        {steps.map((name, index) => <li key={name} aria-current={step === index ? 'step' : undefined}>
          {index + 1}. {name}
        </li>)}
      </ol>
      {step === 0 && <div class="stack">
        <div class="row wrap"><ThemeSwitches disabled={disabled} chooseTheme={chooseTheme}/></div>
        <h3>{t('confirmAgents')}</h3>
        {agents.length ? <ul class="onboarding-agents">
          {agents.map(agent => <li key={agent.id} class="row spread">
            <span>{agentDisplay(agent.id, agent.display_name)}</span>
            <span class="badge">{agent.probe_status ? t(probeLabel[agent.probe_status]) : agent.online ? t('online') : t('unavailable')}</span>
          </li>)}
        </ul> : <>
          <p>{t('noLocalAgents')}</p>
          <div><a href="#settings/agents" onClick={onComplete}>{t('setupAgentsNow')}</a></div>
        </>}
      </div>}
      {step === 1 && <div class="stack">
        <h3>{t('optional')}</h3>
        <p>{t('optionalHint')}</p>
        <div class="row wrap">
          <button type="button" onClick={() => optional(onAddCompute)}>{t('addCompute')}</button>
          <button type="button" onClick={() => optional(onOpenPair)}>{t('pairHosts')}</button>
        </div>
      </div>}
      {step === 2 && <div class="stack">
        <h3>{t('integration')}</h3>
        {isNative() ? <>
          <p>{t('shortcutHint')}</p>
          <div><button type="button" disabled={creating || shortcut?.ok} onClick={() => {
            setShortcut(undefined); setCreating(true);
          }}>{creating ? t('makingShortcut') : t('createShortcut')}</button></div>
          {shortcut && <Notice error={!shortcut.ok}>{shortcut.message}</Notice>}
        </> : <p>{t('browserHint')}</p>}
      </div>}
      <footer class="row spread wrap">
        <button type="button" onClick={onComplete}>{t('skipSetup')}</button>
        <div class="row wrap">
          {step > 0 && <button type="button" onClick={() => setStep(step - 1)}>{t('prev')}</button>}
          <button type="button" class="primary" onClick={step === 2 ? onComplete : () => setStep(step + 1)}>
            {step === 2 ? t('finish') : t('next')}
          </button>
        </div>
      </footer>
    </div>
  </Modal>;
}
