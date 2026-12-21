import { language, t } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import { Emblem } from '../hud';
import { Check } from '../icons';
import { isNative, post } from '../native';
import { availableLocalAgents, type OnboardingStep } from '../onboarding';
import { useStore } from '../state';
import { agentDisplay, commercial, presets, probeLabel, spriteUrl, type Preset } from '../types';
import { Modal, Notice } from '../ui';
import { autoCheckUpdates, saveAutoCheckUpdates } from '../updatePreferences';
import type { SwitchProps } from './TopbarTools';
import './onboarding.css';

const DEFAULT_AGENT_KEY = 'hyperade-default-agent';
const DESKTOP_NOTIFY_KEY = 'hyperade-desktop-notify';
const ISOLATED_WORKTREE_KEY = 'hyperade:isolated-worktree';

type ShellPrefs = { autostart?: boolean | null; shortcut?: boolean | null; close_to_tray?: boolean; error?: string };

function readStorage(key: string): string | null {
  try { return localStorage.getItem(key); }
  catch { return null; }
}

function writeStorage(key: string, value: string) {
  try { localStorage.setItem(key, value); }
  catch { /* Storage can be unavailable. */ }
}

export default function OnboardingModal({ open, step, onStepChange, onPause, onComplete,
  disabled, chooseTheme }: SwitchProps & {
  open: boolean; onComplete: () => void; onAddCompute?: () => void; onOpenPair?: () => void;
  step: OnboardingStep; onStepChange: (step: OnboardingStep) => void; onPause: () => void;
}) {
  const steps = [t('onboardStepLook'), t('onboardStepAgent'), t('onboardStepBg')];
  const local = useStore(state => state.nodes.find(node => node.transport === 'loopback'));
  const theme = useStore(state => state.theme);
  const preset: Preset = Object.hasOwn(presets, theme.preset) ? theme.preset : 'dark';
  const spriteEnabled = theme.sprite_enabled !== false && !commercial;
  const spritePreview = spriteUrl(true, theme.sprite_model || 'codex', 'smile');

  const [defaultAgent, setDefaultAgent] = useState(() => readStorage(DEFAULT_AGENT_KEY) ?? '');
  const [isolated, setIsolated] = useState(() => readStorage(ISOLATED_WORKTREE_KEY) !== 'false');
  const [desktopNotify, setDesktopNotify] = useState(() => readStorage(DESKTOP_NOTIFY_KEY) !== '0');
  const [autoUpdate, setAutoUpdate] = useState(() => autoCheckUpdates());
  const [shellPrefs, setShellPrefs] = useState<ShellPrefs>();
  const [shortcutNotice, setShortcutNotice] = useState<{ ok: boolean; message: string }>();

  const nativeHost = isNative();

  useEffect(() => {
    if (!open || !nativeHost) return;
    const onPrefs = (event: Event) => {
      const detail = (event as CustomEvent<ShellPrefs>).detail;
      if (!detail || typeof detail !== 'object') return;
      setShellPrefs(detail);
      if (detail.error) setShortcutNotice({ ok: false, message: detail.error });
    };
    const onShortcut = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (typeof detail?.ok !== 'boolean' || typeof detail?.message !== 'string') return;
      setShortcutNotice(detail);
      if (detail.ok) setShellPrefs(prev => ({ ...prev, shortcut: true }));
    };
    window.addEventListener('hyperade:shell-prefs', onPrefs);
    window.addEventListener('hyperade:shortcut', onShortcut);
    try { post('get_shell_prefs'); } catch { /* Bridge unavailable. */ }
    return () => {
      window.removeEventListener('hyperade:shell-prefs', onPrefs);
      window.removeEventListener('hyperade:shortcut', onShortcut);
    };
  }, [open, nativeHost]);

  if (!open) return null;

  const agents = availableLocalAgents(local);
  const effectiveAgent = (defaultAgent && agents.some(a => a.id === defaultAgent)
    ? defaultAgent
    : (agents.find(a => a.probe_status === 'ready') ?? agents[0])?.id) ?? '';

  function selectDefaultAgent(id: string) {
    setDefaultAgent(id);
    writeStorage(DEFAULT_AGENT_KEY, id);
  }

  function selectEditHabit(useIsolated: boolean) {
    setIsolated(useIsolated);
    writeStorage(ISOLATED_WORKTREE_KEY, String(useIsolated));
  }

  function toggleDesktopNotify(enabled: boolean) {
    setDesktopNotify(enabled);
    writeStorage(DESKTOP_NOTIFY_KEY, enabled ? '1' : '0');
  }

  function toggleAutoUpdate(enabled: boolean) {
    setAutoUpdate(enabled);
    saveAutoCheckUpdates(enabled);
  }

  function toggleCloseToTray(enabled: boolean) {
    setShellPrefs(prev => ({ ...prev, close_to_tray: enabled }));
    try { post(enabled ? 'set_close_action:tray' : 'set_close_action:exit'); }
    catch { setShortcutNotice({ ok: false, message: t('noDesktop') }); }
  }

  function toggleShortcut(enabled: boolean) {
    setShortcutNotice(undefined);
    setShellPrefs(prev => ({ ...prev, shortcut: enabled }));
    try { post(enabled ? 'set_shortcut:on' : 'set_shortcut:off'); }
    catch { setShortcutNotice({ ok: false, message: t('noDesktop') }); }
  }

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

      {step === 0 && <div class="stack onboarding-pane">
        <section class="onboarding-card stack">
          <div class="row spread wrap">
            <h3>{t('onboardThemeTitle')}</h3>
            <div class="onboarding-lang-switch row" role="group" aria-label={t('onboardLangSwitch')}>
              <button type="button" class="chip" aria-pressed={language !== 'en'} disabled={disabled}
                onClick={() => chooseTheme({ locale: 'zh-CN' })}>{t('zhShort')}</button>
              <button type="button" class="chip" aria-pressed={language === 'en'} disabled={disabled}
                onClick={() => chooseTheme({ locale: 'en' })}>{t('enShort')}</button>
            </div>
          </div>
          <div class="onboarding-theme-cards">
            {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button"
              class="onboarding-choice onboarding-theme-card" aria-pressed={preset === id} disabled={disabled}
              onClick={() => chooseTheme({ preset: id })}>
              <span class={'theme-dot ' + id} aria-hidden="true">{preset === id && <Check size={12}/>}</span>
              <strong>{t(presets[id].label)}</strong>
            </button>)}
          </div>
        </section>

        <section class="onboarding-card stack">
          <h3>{t('onboardStyleTitle')}</h3>
          {!commercial ? <div class="onboarding-choice-grid">
            <button type="button" class="onboarding-choice onboarding-style-card" aria-pressed={spriteEnabled}
              disabled={disabled} onClick={() => chooseTheme({ sprite_enabled: true })}>
              <span class="onboarding-style-preview" aria-hidden="true">
                {spritePreview ? <img src={spritePreview} alt="" class="onboarding-style-art"/> : <Emblem/>}
              </span>
              <strong>{t('onboardStyleSprites')}</strong>
              <small>{t('onboardStyleSpritesDesc')}</small>
            </button>
            <button type="button" class="onboarding-choice onboarding-style-card" aria-pressed={!spriteEnabled}
              disabled={disabled} onClick={() => chooseTheme({ sprite_enabled: false })}>
              <span class="onboarding-style-preview onboarding-style-emblem" aria-hidden="true"><Emblem/></span>
              <strong>{t('onboardStyleMinimal')}</strong>
              <small>{t('onboardStyleMinimalDesc')}</small>
            </button>
          </div> : <div class="onboarding-choice onboarding-style-card" aria-pressed="true">
            <span class="onboarding-style-preview onboarding-style-emblem" aria-hidden="true"><Emblem/></span>
            <strong>{t('onboardStyleMinimal')}</strong>
            <small>{t('onboardStyleMinimalDesc')}</small>
          </div>}
        </section>
      </div>}

      {step === 1 && <div class="stack onboarding-pane">
        <section class="onboarding-card stack">
          <h3>{t('onboardAgentTitle')}</h3>
          <p class="muted">{t('onboardAgentDesc')}</p>
          {agents.length ? <ul class="onboarding-agents">
            {agents.map(agent => {
              const picked = effectiveAgent === agent.id;
              return <li key={agent.id}>
                <button type="button" class="onboarding-agent-btn row spread" aria-pressed={picked}
                  onClick={() => selectDefaultAgent(agent.id)}>
                  <span>{agentDisplay(agent.id, agent.display_name)}</span>
                  <span class="row">
                    {picked && <span class="badge is-primary">{t('onboardDefaultBadge')}</span>}
                    <span class={agent.probe_status === 'ready' ? 'badge good' : 'badge'}>
                      {agent.probe_status ? t(probeLabel[agent.probe_status]) : agent.online ? t('online') : t('unavailable')}
                    </span>
                  </span>
                </button>
              </li>;
            })}
          </ul> : <>
            <p>{t('noLocalAgents')}</p>
            <button type="button" class="onboarding-inline-btn" onClick={() => {
              onPause();
              location.hash = '#settings/agents';
            }}>{t('setupAgentsNow')}</button>
          </>}
        </section>

        <section class="onboarding-card stack">
          <h3>{t('onboardEditHabitTitle')}</h3>
          <div class="onboarding-choice-grid">
            <button type="button" class="onboarding-choice onboarding-habit-card" aria-pressed={!isolated}
              onClick={() => selectEditHabit(false)}>
              <strong>{t('onboardSafeModeTitle')}</strong>
              <small>{t('onboardSafeModeDesc')}</small>
            </button>
            <button type="button" class="onboarding-choice onboarding-habit-card" aria-pressed={isolated}
              onClick={() => selectEditHabit(true)}>
              <strong>{t('onboardAutoModeTitle')}</strong>
              <small>{t('onboardAutoModeDesc')}</small>
            </button>
          </div>
        </section>
      </div>}

      {step === 2 && <div class="stack onboarding-pane">
        <section class="onboarding-card onboarding-integration stack">
          <h3>{t('onboardBgTitle')}</h3>
          {nativeHost ? <div class="stack onboarding-switch-list">
            <label class="onboarding-switch-row">
              <span class="onboarding-switch-meta">
                <strong>{t('onboardTrayTitle')}</strong>
                <small>{t('onboardTrayDesc')}</small>
              </span>
              <input type="checkbox" class="ios-switch" checked={shellPrefs?.close_to_tray !== false}
                onChange={e => toggleCloseToTray(e.currentTarget.checked)}/>
            </label>
            <label class="onboarding-switch-row">
              <span class="onboarding-switch-meta">
                <strong>{t('onboardShortcutTitle')}</strong>
                <small>{t('onboardShortcutDesc')}</small>
              </span>
              <input type="checkbox" class="ios-switch" checked={shellPrefs?.shortcut === true}
                onChange={e => toggleShortcut(e.currentTarget.checked)}/>
            </label>
            {shortcutNotice && <Notice error={!shortcutNotice.ok}>{shortcutNotice.message}</Notice>}
          </div> : <p class="muted">{t('onboardWebBgHint')}</p>}
        </section>

        <section class="onboarding-card stack">
          <h3>{t('onboardAlertTitle')}</h3>
          <div class="stack onboarding-switch-list">
            <label class="onboarding-switch-row">
              <span class="onboarding-switch-meta">
                <strong>{t('onboardNotifyTitle')}</strong>
                <small>{t('onboardNotifyDesc')}</small>
              </span>
              <input type="checkbox" class="ios-switch" checked={desktopNotify}
                onChange={e => toggleDesktopNotify(e.currentTarget.checked)}/>
            </label>
            <label class="onboarding-switch-row">
              <span class="onboarding-switch-meta">
                <strong>{t('onboardAutoUpdateTitle')}</strong>
                <small>{t('onboardAutoUpdateDesc')}</small>
              </span>
              <input type="checkbox" class="ios-switch" checked={autoUpdate}
                onChange={e => toggleAutoUpdate(e.currentTarget.checked)}/>
            </label>
          </div>
        </section>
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
