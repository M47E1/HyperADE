import { lazy } from '../kit';
import { useEffect, useRef, useState } from 'preact/hooks';
import type { navLayout, SetupActions } from '../App';
import { t } from '../i18n';
import { readThreads } from '../routeApi';
import { getCommanderBusy, getState, selectCommander, useStore, type KnownNode, type Selection } from '../state';
import { agentDisplay, commercial, type ThemeConfig, type Thread } from '../types';
import * as ui from '../ui';
import type { SwitchProps } from './TopbarTools';
import './commandPalette.css';

const GlobalSearchModal = lazy(() => import('./GlobalSearchModal'));
type Command = { label: string; run: () => void; keywords?: string; keepOpen?: boolean };
type Props = SwitchProps & { close: () => void; setup?: SetupActions; slots: ReturnType<typeof navLayout> };

// App already passes every extension slot, even in compact mode. Keep the
// desktop supplement in this lazy chunk: exporting roomNavTabs from the
// shell costs first-paint bytes. The C2 matrix checks parity with App.
function desktopTabs({ mobileClient, ready, demo, canCheck, roomsUnavailable }:
  Parameters<typeof import('../App').roomNavTabs>[1]): Props['slots'] {
  if (mobileClient) return [];
  if (demo || canCheck) return ['rooms', 'automations'];
  return ready && !roomsUnavailable ? ['rooms'] : [];
}

export function matchCommands(commands: Command[], query: string) {
  const compact = (s: string) => s.toLowerCase().replace(/\s/g, '');
  const needle = compact(query);
  if (!needle) return commands;
  const direct: Command[] = [], fuzzy: Command[] = [];
  for (const command of commands) {
    const text = compact(command.label + (command.keywords ?? ''));
    if (text.includes(needle)) direct.push(command);
    else {
      let i = 0;
      for (const char of text) if (char === needle[i]) i++;
      if (i === needle.length) fuzzy.push(command);
    }
  }
  return direct.concat(fuzzy);
}

export function commandsFor(nodes: KnownNode[], selection: Selection, recent: Thread[], theme: ThemeConfig,
  { chooseTheme, disabled, setup, slots }: Props, busy = false, openSearch?: () => void) {
  const commands: Command[] = [];
  const add = (label: string, run: () => void, keywords?: string) => commands.push({ label, run, keywords });
  const open = (next: Selection) => {
    if (getCommanderBusy(getState(), selection) && next.intent !== 'diff') return;
    selectCommander(next);
    location.hash = '#commander';
  };
  if (!busy && openSearch) commands.push({ label: t('globalSearch'), run: openSearch, keepOpen: true });
  if (selection.adapter) {
    if (!busy) add(t('paletteNew'), () => open({ ...selection, thread: '', intent: 'new' }));
    add(t('paletteDiff'), () => open({ ...selection, intent: 'diff' }));
  }
  if (!busy) for (const node of nodes) {
    const adapters = node.adapters;
    if (!adapters.length) continue;
    const preferred = adapters.find(a => a.id === selection.adapter && a.online !== false)
      ?? adapters.find(a => a.online !== false) ?? adapters[0];
    const switchTo = (adapter: string) => open(node.id === selection.node && adapter === selection.adapter
      ? selection : { node: node.id, adapter, workspace: '', thread: '' });
    add(t('paletteNode', { name: node.name }), () => switchTo(preferred.id), node.id);
    if (node.id === selection.node) for (const { id, display_name } of adapters) {
      add(t('paletteEngine', { name: agentDisplay(id, display_name) }), () => switchTo(id), id);
    }
  }
  if (!disabled) {
    for (const preset of ['dark', 'light', 'geek'] as const) {
      add(t('paletteTheme', { name: t(preset) }), () => chooseTheme({ preset }), preset);
    }
    if (!commercial) add(t(theme.sprite_enabled ? 'switchToMinimal' : 'switchToSprites'),
      () => chooseTheme({ sprite_enabled: !theme.sprite_enabled }), t('minimal'));
    add(t('switchToEnglish'), () => chooseTheme({ locale: 'en' }), 'en');
    add(t('switchToChinese'), () => chooseTheme({ locale: 'zh-CN' }), 'zh-CN');
  }
  if (setup) {
    add(t('pairHosts'), setup.onOpenPair);
    add(t('addColab'), setup.onOpenColab);
  }
  add(t('settings'), () => { location.hash = '#settings'; });
  add(t('paletteModules'), () => { location.hash = '#settings/extensions'; });
  for (const item of slots) {
    if (typeof item === 'string') add(t(item), () => { location.hash = '#' + item; }, item);
    else add(item.slot.label || item.ext.name, () => { location.hash = '#' + item.key; });
  }
  if (!busy) for (const row of recent) {
    add(t('paletteRecent', { title: row.title || t('untitled') }),
      () => open({ ...selection, thread: row.id, workspace: row.id === selection.thread ? selection.workspace : '', intent: 'chat' }));
  }
  return commands;
}

export default function CommandPalette(props: Props) {
  const nodes = useStore(state => state.nodes);
  const selection = useStore(state => state.selection);
  const epoch = useStore(state => state.epoch);
  const busy = !!useStore(getCommanderBusy);
  const theme = useStore(state => state.theme);
  const ready = useStore(state => !!state.mesh);
  const demo = useStore(state => state.demo);
  const canCheck = useStore(state => state.mesh?.can_check_update === true);
  const roomsUnavailable = useStore(state => state.roomsUnavailable);
  const trigger = useRef(globalThis.document?.activeElement);
  const extensions = useStore(state => state.extensions);
  const tabs = desktopTabs({
    mobileClient: typeof document !== 'undefined' && ui.isMobileClient(), ready, demo, canCheck, roomsUnavailable,
  });
  const [recent, setRecent] = useState<Thread[]>([]);
  const [searching, setSearching] = useState(false);
  const [query, setQuery] = useState('');
  const [index, setIndex] = useState(0);
  const selected = useRef<HTMLButtonElement>(null);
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
  const slots = [...new Set([...props.slots, ...tabs])].filter(item =>
    typeof item === 'string' || extensions.includes(item.ext));
  const results = matchCommands(commandsFor(nodes, selection, recent, theme, { ...props, slots }, busy, () => setSearching(true)), query);
  const active = Math.min(index, results.length - 1);
  useEffect(() => { selected.current?.scrollIntoView({ block: 'nearest' }); }, [active, query]);
  function run(command: Command) {
    if (!command.keepOpen) props.close();
    command.run();
  }
  if (searching) return <GlobalSearchModal key={epoch} trigger={trigger.current} close={props.close}/>;
  return <ui.Modal title={t('commandPalette')} dirty={false} trigger={trigger.current} close={props.close}>
    <div class="stack command-palette">
      <input autoFocus role="combobox" aria-label={t('paletteSearch')} placeholder={t('paletteSearch')}
        aria-expanded="true" aria-controls="commands" aria-activedescendant={active < 0 ? undefined : 'command-' + active}
        value={query} onInput={e => { setQuery(e.currentTarget.value); setIndex(0); }}
        onKeyDown={e => {
          if (e.isComposing) return;
          if (e.key === 'Escape') props.close();
          else if (e.key === 'Enter' && results[active]) run(results[active]);
          else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && results.length) {
            setIndex((active + (e.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length);
          } else return;
          e.preventDefault();
        }}/>
      <div id="commands" role="listbox" aria-label={t('commandPalette')}>
        {results.map((command, i) => <button type="button" role="option" tabIndex={-1} id={'command-' + i}
          aria-selected={i === active} ref={i === active ? selected : undefined}
          onClick={() => run(command)}>{command.label}</button>)}
      </div>
      {!results.length && <small role="status">{t('paletteEmpty')}</small>}
    </div>
  </ui.Modal>;
}
