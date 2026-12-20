import { t } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import { createDesktopShortcut, isNative } from '../native';
import { availableLocalAgents, type OnboardingStep } from '../onboarding';
import { useStore } from '../state';
import { agentDisplay, probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import { ThemePresets, ThemeSwitches, type SwitchProps } from './TopbarTools';
import './onboarding.css';

export default function OnboardingModal({ open, step, onStepChange, onPause, onComplete, onAddCompute, onOpenPair,
  disabled, chooseTheme }: SwitchProps & {
  open: boolean; onComplete: () => void; onAddCompute: () => void; onOpenPair: () => void;
  step: OnboardingStep; onStepChange: (step: OnboardingStep) => void; onPause: () => void;
}) {
  const steps = [t('localAgents'), t('computePair'), t('integration')];
  const local = useStore(state => state.nodes.find(node => node.transport === 'loopback'));
  const preset = useStore(state => state.theme.preset);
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
  return <Modal title={t('welcome')} close={onComplete}>
    <div class="stack onboarding">
      <ol class="onboarding-steps" aria-label={t('steps')}>
        {steps.map((name, index) => <li key={index}>
          <button type="button" class="onboarding-step" aria-current={step === index ? 'step' : undefined}
            onClick={() => onStepChange(index as OnboardingStep)}>
            <span>{index + 1}</span>{name}
          </button>
        </li>)}
      </ol>
      {step === 0 && <div class="stack">
        <div class="onboarding-switches row spread wrap">
          <ThemePresets preset={preset} disabled={disabled} chooseTheme={chooseTheme}/>
          <div class="row"><ThemeSwitches disabled={disabled} chooseTheme={chooseTheme}/></div>
        </div>
        <h3>{t('confirmAgents')}</h3>
        {agents.length ? <ul class="onboarding-agents">
          {agents.map(agent => <li key={agent.id} class="row spread">
            <span>{agentDisplay(agent.id, agent.display_name)}</span>
            <span class={agent.probe_status === 'ready' ? 'badge good' : 'badge'}>
              {agent.probe_status ? t(probeLabel[agent.probe_status]) : agent.online ? t('online') : t('unavailable')}
            </span>
          </li>)}
        </ul> : <>
          <p>{t('noLocalAgents')}</p>
          <button type="button" class="onboarding-inline-btn" onClick={() => {
            onPause();
            location.hash = '#settings/agents';
          }}>{t('setupAgentsNow')}</button>
        </>}
      </div>}
      {step === 1 && <div class="stack">
        <h3>{t('optional')}</h3>
        <p>{t('optionalHint')}</p>
        <div class="onboarding-actions">
          <button type="button" class="onboarding-action-card" onClick={onAddCompute}>
            <strong>{t('addCompute')}</strong><small>{t('computeCardHint')}</small><span aria-hidden="true">→</span>
          </button>
          <button type="button" class="onboarding-action-card" onClick={onOpenPair}>
            <strong>{t('pairHosts')}</strong><small>{t('pairCardHint')}</small><span aria-hidden="true">→</span>
          </button>
        </div>
        <section class="onboarding-direct stack">
          <strong>{t('directTitle')}</strong>
          {local?.tailscale_ip && <code>{local.tailscale_ip}</code>}
          <small>{t('directHint')}</small>
        </section>
        <details class="onboarding-advanced">
          <summary>{t('advancedAccess')}</summary>
          <p>{t('advancedHint')}</p>
        </details>
      </div>}
      {step === 2 && <div class="onboarding-integration stack">
        <h3>{t('integration')}</h3>
        {isNative() ? <>
          <p>{t('shortcutHint')}</p>
          <button type="button" class="onboarding-inline-btn" disabled={creating || shortcut?.ok} onClick={() => {
            setShortcut(undefined); setCreating(true);
          }}>{creating ? t('makingShortcut') : t('createShortcut')}</button>
          {shortcut && <Notice error={!shortcut.ok}>{shortcut.message}</Notice>}
        </> : <p>{t('browserHint')}</p>}
      </div>}
      <footer class="onboarding-footer row spread wrap">
        <button type="button" class="ghost" onClick={onComplete}>{t('skipSetup')}</button>
        <div class="row wrap">
          {step > 0 && <button type="button" onClick={() => onStepChange(step === 2 ? 1 : 0)}>{t('prev')}</button>}
          <button type="button" class="primary" onClick={step === 2 ? onComplete : () => onStepChange(step === 0 ? 1 : 2)}>
            {step === 2 ? t('finish') : t('next')}
          </button>
        </div>
      </footer>
    </div>
  </Modal>;
}
