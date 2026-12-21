import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import type { navLayout, SetupActions } from '../App';
import { language, t, withScope } from '../i18n';
import { Check, SearchIcon } from '../icons';
import { lazy } from '../kit';
import { isAvailableAgent } from '../onboarding';
import { readThreads } from '../routeApi';
import { getCommanderBusy, selectCommander, useStore, type KnownNode, type Selection } from '../state';
import { commercial, presets, type Preset, type ThemeConfig, type Thread } from '../types';
import * as ui from '../ui';
import type { SettingSearchEntry } from './settingsSearch';
import './addHubModal.css';

const GlobalSearchModal = lazy(() => import('./GlobalSearchModal'));
const loadPalette = () => withScope('commander', import('./CommandPalette'));
const loadSettingsSearch = () => import('./settingsSearch');
const DEFAULT_AGENT_KEY = 'hyperade-default-agent';

export interface AddHubProps {
  close: () => void;
  canAdd?: boolean;
  focusSearch?: boolean;
  disabled?: boolean;
  chooseTheme?: (patch: Partial<ThemeConfig>) => void;
  setup?: SetupActions;
  slots?: ReturnType<typeof navLayout>;
  onOpenPair: () => void;
  onOpenQr: () => void;
  onOpenSsh: () => void;
  onOpenColab: () => void;
  onAddCompute: () => void;
  onAddPeripheral: () => void;
}

export type StartSearchHit = {
  id: string;
  label: string;
  desc?: string;
  tag?: string;
  keepOpen?: boolean;
  run: () => void;
};

export function pickDefaultChatTarget(
  nodes: readonly KnownNode[],
  selection: Selection,
  preferredAgent?: string | null,
): Selection | undefined {
  const ordered = [
    ...nodes.filter(n => n.transport === 'loopback'),
    ...nodes.filter(n => n.transport !== 'loopback' && n.online !== false),
    ...nodes.filter(n => n.transport !== 'loopback' && n.online === false),
  ];
  if (preferredAgent) {
    for (const node of ordered) {
      const match = node.adapters.find(a => a.id === preferredAgent && isAvailableAgent(a));
      if (match) return { node: node.id, adapter: match.id, workspace: '', thread: '', intent: 'new' };
    }
  }
  if (selection.node && selection.adapter) {
    const current = nodes.find(n => n.id === selection.node && n.adapters.some(a => a.id === selection.adapter));
    if (current) return { node: current.id, adapter: selection.adapter, workspace: '', thread: '', intent: 'new' };
  }
  for (const node of ordered) {
    const ready = node.adapters.find(a => a.probe_status === 'ready' && isAvailableAgent(a))
      ?? node.adapters.find(isAvailableAgent);
    if (ready) return { node: node.id, adapter: ready.id, workspace: '', thread: '', intent: 'new' };
  }
  const fallback = ordered.find(n => n.adapters.length > 0);
  if (fallback) return { node: fallback.id, adapter: fallback.adapters[0].id, workspace: '', thread: '', intent: 'new' };
  return undefined;
}

function readDefaultAgent(): string | null {
  try { return localStorage.getItem(DEFAULT_AGENT_KEY); }
  catch { return null; }
}

function openSettingTarget(section: string, targetId: string) {
  location.hash = '#settings/' + section;
  if (typeof document === 'undefined' || typeof requestAnimationFrame !== 'function') return;
  const locate = (tries: number) => {
    const el = document.querySelector<HTMLElement>(`[data-setting-id="${targetId}"]`);
    if (el && (el.offsetHeight > 0 || el.children.length > 0)) {
      el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      el.classList.remove('setting-target-flash');
      void el.offsetWidth;
      el.classList.add('setting-target-flash');
      window.setTimeout(() => el.classList.remove('setting-target-flash'), 1600);
      return;
    }
    if (tries > 0) requestAnimationFrame(() => locate(tries - 1));
  };
  requestAnimationFrame(() => locate(12));
}

export default function AddHubModal({
  close, canAdd = true, focusSearch = false, disabled = false, chooseTheme, setup, slots = [],
  onOpenPair, onOpenQr, onOpenSsh, onOpenColab, onAddCompute, onAddPeripheral,
}: AddHubProps) {
  const nodes = useStore(state => state.nodes);
  const selection = useStore(state => state.selection);
  const theme = useStore(state => state.theme);
  const epoch = useStore(state => state.epoch);
  const busy = !!useStore(getCommanderBusy);
  const extensions = useStore(state => state.extensions);

  const trigger = useRef(globalThis.document?.activeElement);
  const inputRef = useRef<HTMLInputElement>(null);
  const selectedRef = useRef<HTMLButtonElement>(null);

  const [query, setQuery] = useState('');
  const [index, setIndex] = useState(0);
  const [globalSearch, setGlobalSearch] = useState(false);
  const [recent, setRecent] = useState<Thread[]>([]);
  const [paletteMod, setPaletteMod] = useState<typeof import('./CommandPalette')>();
  const [searchSettingsFn, setSearchSettingsFn] = useState<(q: string, lang?: 'zh-CN' | 'en') => SettingSearchEntry[]>();

  const searching = query.trim().length > 0;
  const preset: Preset = Object.hasOwn(presets, theme.preset) ? theme.preset : 'dark';

  useEffect(() => {
    if (focusSearch) inputRef.current?.focus();
  }, [focusSearch]);

  useEffect(() => {
    let cancelled = false;
    void loadPalette().then(mod => { if (!cancelled) setPaletteMod(mod); }).catch(() => {});
    void loadSettingsSearch().then(mod => { if (!cancelled) setSearchSettingsFn(() => mod.searchSettings); }).catch(() => {});
    return () => { cancelled = true; };
  }, []);

  const { node, adapter } = selection;
  useEffect(() => {
    setRecent([]);
    if (!adapter) return;
    const controller = new AbortController();
    void readThreads({ node, adapter }, controller.signal).then(page => {
      if (!controller.signal.aborted) setRecent(page.threads.slice(0, 10));
    }).catch(() => {});
    return () => controller.abort();
  }, [node, adapter, epoch]);

  const activeSlots = useMemo(
    () => slots.filter(item => typeof item === 'string' || extensions.includes(item.ext)),
    [slots, extensions],
  );

  const results = useMemo<StartSearchHit[]>(() => {
    const trimmed = query.trim();
    if (!trimmed) return [];
    const hits: StartSearchHit[] = [];
    const lang: 'zh-CN' | 'en' = language === 'en' ? 'en' : 'zh-CN';
    if (paletteMod) {
      const allCommands = paletteMod.commandsFor(
        nodes, selection, recent, theme,
        { close, chooseTheme: chooseTheme ?? (() => {}), disabled, setup, slots: activeSlots },
        busy,
        () => setGlobalSearch(true),
      );
      const matched = paletteMod.matchCommands(allCommands, trimmed);
      matched.forEach((cmd, i) => {
        if (cmd.keepOpen) return;
        hits.push({
          id: 'cmd-' + i,
          label: cmd.label,
          tag: t('startCommandTag'),
          run: cmd.run,
        });
      });
    }
    if (searchSettingsFn) {
      for (const entry of searchSettingsFn(trimmed, lang)) {
        hits.push({
          id: 'setting-' + entry.id,
          label: entry.title[lang],
          desc: entry.desc[lang],
          tag: t('startSettingTag'),
          run: () => openSettingTarget(entry.section, entry.targetId),
        });
      }
    }
    if (!busy) {
      hits.push({
        id: 'fulltext-search',
        label: t('startFullTextSearch'),
        tag: t('startCommandTag'),
        keepOpen: true,
        run: () => setGlobalSearch(true),
      });
    }
    return hits;
  }, [query, paletteMod, searchSettingsFn, nodes, selection, recent, theme, close, chooseTheme, disabled, setup, activeSlots, busy]);

  const active = results.length ? Math.min(index, results.length - 1) : -1;
  useEffect(() => { if (searching) selectedRef.current?.scrollIntoView({ block: 'nearest' }); }, [active, query, searching]);

  function runHit(hit: StartSearchHit) {
    if (!hit.keepOpen) close();
    hit.run();
  }

  function startNewChat() {
    const target = pickDefaultChatTarget(nodes, selection, readDefaultAgent());
    if (target) selectCommander(target);
    location.hash = '#commander';
    close();
  }

  function jumpTo(hash: string) {
    location.hash = hash;
    close();
  }

  if (globalSearch) return <GlobalSearchModal key={epoch} trigger={trigger.current} close={close}/>;

  return <ui.Modal title={t('startHub')} dirty={false} trigger={trigger.current} close={close}>
    <div class="start-hub stack">
      {!searching ? <div class="add-hub-grid">
        <section class="add-hub-card">
          <h3>{t('startLayerDirect')}</h3>
          <p class="muted">{t('startLayerDirectDesc')}</p>
          <div class="row wrap add-hub-actions">
            <button type="button" class="primary" onClick={startNewChat}>{t('startNewChat')}</button>
            <button type="button" onClick={() => jumpTo('#rooms')}>{t('startSwarm')}</button>
            <button type="button" onClick={() => jumpTo('#automations')}>{t('startAutomations')}</button>
            <button type="button" onClick={() => jumpTo('#drop')}>{t('startDrop')}</button>
          </div>
        </section>
        {canAdd && <section class="add-hub-card">
          <h3>{t('startLayerConnect')}</h3>
          <p class="muted">{t('startLayerConnectDesc')}</p>
          <div class="row wrap add-hub-actions">
            <button type="button" onClick={onOpenQr}>{t('addHubMobileQr')}</button>
            <button type="button" onClick={onOpenPair}>{t('pairHosts')}</button>
            <button type="button" onClick={onOpenSsh}>{t('addHubSshBtn')}</button>
            <button type="button" onClick={onOpenColab}>{t('addHubColabBtn')}</button>
            <button type="button" onClick={onAddCompute}>{t('addHubLocalCompute')}</button>
          </div>
        </section>}
        <section class="add-hub-card">
          <h3>{t('startLayerAppear')}</h3>
          <p class="muted">{t('startLayerAppearDesc')}</p>
          <div class="row wrap add-hub-actions start-hub-themes">
            {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button"
              class="start-theme-btn" aria-pressed={preset === id} disabled={disabled || !chooseTheme}
              onClick={() => chooseTheme?.({ preset: id })}>
              <span class={'theme-dot ' + id} aria-hidden="true">{preset === id && <Check size={12}/>}</span>
              <span>{t(presets[id].label)}</span>
            </button>)}
          </div>
          <div class="row wrap add-hub-actions">
            {!commercial && <button type="button" aria-pressed={theme.sprite_enabled} disabled={disabled || !chooseTheme}
              onClick={() => chooseTheme?.({ sprite_enabled: !theme.sprite_enabled })}>
              {theme.sprite_enabled ? t('startSpriteOn') : t('startSpriteOff')}
            </button>}
            <button type="button" onClick={() => jumpTo('#settings/appearance')}>{t('startWallpaper')}</button>
            <button type="button" onClick={onAddPeripheral}>{t('startExtCenter')}</button>
          </div>
        </section>
      </div> : <div class="start-hub-results stack">
        <div id="start-hub-list" class="start-hub-list" role="listbox" aria-label={t('startSearchLabel')}>
          {results.map((hit, i) => <button key={hit.id} type="button" role="option" tabIndex={-1}
            id={'start-hit-' + i} class="start-hub-option" aria-selected={i === active}
            ref={i === active ? selectedRef : undefined} onClick={() => runHit(hit)}>
            <span class="start-hub-opt-main">
              <strong>{hit.label}</strong>
              {hit.desc && <small class="start-hub-opt-desc">{hit.desc}</small>}
            </span>
            {hit.tag && <span class="badge start-hub-opt-tag">{hit.tag}</span>}
          </button>)}
        </div>
        {!results.length && <small role="status" class="muted">{t('startSearchEmpty')}</small>}
      </div>}
      <div class="start-hub-search">
        <SearchIcon size={15}/>
        <input ref={inputRef} type="search" role="combobox" autoFocus={focusSearch}
          aria-label={t('startSearchLabel')} placeholder={t('startSearchPlaceholder')}
          aria-expanded={searching} aria-controls="start-hub-list"
          aria-activedescendant={searching && active >= 0 ? 'start-hit-' + active : undefined}
          value={query}
          onInput={e => { setQuery(e.currentTarget.value); setIndex(0); }}
          onKeyDown={e => {
            if (e.isComposing) return;
            if (e.key === 'Escape') {
              e.preventDefault();
              if (query) { setQuery(''); setIndex(0); }
              else close();
            } else if (e.key === 'Enter' && searching && active >= 0 && results[active]) {
              e.preventDefault();
              runHit(results[active]);
            } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && searching && results.length) {
              e.preventDefault();
              setIndex((active + (e.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length);
            }
          }}/>
        {query && <button type="button" class="start-hub-clear" aria-label={t('startSearchClear')}
          onClick={() => { setQuery(''); setIndex(0); inputRef.current?.focus(); }}>×</button>}
      </div>
    </div>
  </ui.Modal>;
}
