import { t as tx, useScope } from '../i18n/modals';
import { useEffect, useState } from 'preact/hooks';
import { t, useLocale } from '../i18n';
import { createDesktopShortcut, isNative } from '../native';
import { useStore } from '../state';
import { agentDisplay, commercial, probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import { useQuickPreferences } from './quickPrefs';
import './onboarding.css';

const steps = () => [tx('onboard.stepLocalAgent'), tx('onboard.stepComputePair'), tx('onboard.stepDesktop')];

export default function OnboardingModal({ open, onComplete, onAddCompute, onOpenPair }: {
  open: boolean; onComplete: () => void; onAddCompute: () => void; onOpenPair: () => void;
}) {
  useScope();
  const local = useStore(state => state.nodes.find(node => node.transport === 'loopback'));
  const theme = useStore(state => state.theme);
  const themeLoaded = useStore(state => state.themeLoaded);
  const locale = useLocale();
  const { savingPreference, preferenceError, changePreference } = useQuickPreferences();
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
      setShortcut({ ok: false, message: tx('onboard.shortcutTimeout') });
      setCreating(false);
    }, 5000);
    try { createDesktopShortcut(); }
    catch {
      setShortcut({ ok: false, message: tx('onboard.shortcutUnreachable') });
      setCreating(false);
    }
    return () => {
      window.clearTimeout(timeout);
      window.removeEventListener('hyperade:shortcut', receive);
    };
  }, [creating]);

  if (!open) return null;

  const optional = (action: () => void) => { setStep(2); action(); };
  return <Modal title={tx('onboard.title')} close={onComplete}>
    <div class="stack onboarding">
      <ol class="onboarding-steps" aria-label={tx('onboard.progressAria')}>
        {steps().map((name, index) => <li key={index} aria-current={step === index ? 'step' : undefined}>
          {index + 1}. {name}
        </li>)}
      </ol>
      {step === 0 && <div class="stack">
        <h3>{tx('onboard.confirmAgentTitle')}</h3>
        <div class="row wrap onboarding-quickbar">
          <div class="onboarding-languages" role="group" aria-label={t('settings.language')}>
            {(['en', 'zh-CN'] as const).map(option => <button type="button" key={option}
              aria-label={t(option === 'en' ? 'topbar.switchToEn' : 'topbar.switchToZh')}
              aria-pressed={locale === option} disabled={!themeLoaded || savingPreference}
              onClick={() => {
                if (theme.locale !== option) void changePreference({ locale: option });
              }}>{option === 'en' ? 'EN' : t('settings.languageZhCN')}</button>)}
          </div>
          {!commercial && <button type="button" aria-pressed={!theme.sprite_enabled} disabled={!themeLoaded || savingPreference}
            onClick={() => void changePreference({ sprite_enabled: !theme.sprite_enabled })}>
            {t('settings.minimalPortrait')}
          </button>}
        </div>
        {preferenceError && <Notice error>{preferenceError}</Notice>}
        {local?.adapters.length ? <ul class="onboarding-agents">
          {local.adapters.map(agent => <li key={agent.id} class="row spread">
            <span>{agentDisplay(agent.id, agent.display_name)}</span>
            <span class="badge">{agent.probe_status ? probeLabel(agent.probe_status) : agent.online ? tx('onboard.statusOnline') : tx('onboard.statusNotReady')}</span>
          </li>)}
        </ul> : <p>{tx('onboard.noAgentFound')}</p>}
      </div>}
      {step === 1 && <div class="stack">
        <h3>{tx('onboard.computePairTitle')}</h3>
        <p>{tx('onboard.computePairDesc')}</p>
        <div class="row wrap">
          <button type="button" onClick={() => optional(onAddCompute)}>{tx('onboard.addCompute')}</button>
          <button type="button" onClick={() => optional(onOpenPair)}>{tx('onboard.pairDevices')}</button>
        </div>
      </div>}
      {step === 2 && <div class="stack">
        <h3>{tx('onboard.desktopTitle')}</h3>
        {isNative() ? <>
          <p>{tx('onboard.desktopDesc')}</p>
          <div><button type="button" disabled={creating || shortcut?.ok} onClick={() => {
            setShortcut(undefined); setCreating(true);
          }}>{creating ? tx('onboard.creatingShortcut') : tx('onboard.createShortcut')}</button></div>
          {shortcut && <Notice error={!shortcut.ok}>{shortcut.message}</Notice>}
        </> : <p>{tx('onboard.browserFallback')}</p>}
      </div>}
      <footer class="row spread wrap">
        <button type="button" onClick={onComplete}>{tx('onboard.skip')}</button>
        <div class="row wrap">
          {step > 0 && <button type="button" onClick={() => setStep(step - 1)}>{tx('onboard.prev')}</button>}
          <button type="button" class="primary" onClick={step === 2 ? onComplete : () => setStep(step + 1)}>
            {step === 2 ? tx('onboard.finish') : tx('onboard.next')}
          </button>
        </div>
      </footer>
    </div>
  </Modal>;
}
