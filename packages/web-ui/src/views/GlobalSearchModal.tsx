import { useEffect, useRef, useState } from 'preact/hooks';
import { apiFetch, errorText } from '../api';
import { t } from '../i18n';
import { getCommanderBusy, getState, selectCommander, useStore } from '../state';
import { agentDisplay } from '../types';
import { Modal } from '../ui';
import './commandPalette.css';

type Hit = { node_id: string; adapter_id: string; thread_id: string; title: string; workspace_name?: string; snippet: string };

function highlight(text: string, term: string) {
  const start = text.toLowerCase().indexOf(term.toLowerCase());
  if (start < 0) return text;
  const end = start + term.length;
  return <>{text.slice(0, start)}<mark>{text.slice(start, end)}</mark>{text.slice(end)}</>;
}

export default function GlobalSearchModal({ close, trigger }: { close: () => void; trigger?: Element | null }) {
  const nodes = useStore(state => state.nodes);
  const busy = !!useStore(getCommanderBusy);
  const [query, setQuery] = useState('');
  const [node, setNode] = useState('');
  const [adapter, setAdapter] = useState('');
  const [page, setPage] = useState<{ path: string; results: Hit[]; error?: string }>();
  const [index, setIndex] = useState(0);
  const selected = useRef<HTMLButtonElement>(null);
  const adapters = new Map(nodes.filter(n => !node || n.id === node)
    .flatMap(n => n.adapters.map(a => [a.id, agentDisplay(a.id, a.display_name)] as const)));
  const q = query.trim();
  const params = new URLSearchParams({ q });
  if (node) params.set('node_id', node);
  if (adapter) params.set('adapter_id', adapter);
  const path = q ? '/api/search?' + params : '';

  useEffect(() => {
    setIndex(0);
    if (!path) return;
    const controller = new AbortController();
    const { signal } = controller;
    const timer = setTimeout(() => {
      void apiFetch<{ results: Hit[] }>(path, { signal }).then(({ results }) => {
        if (!signal.aborted) setPage({ path, results });
      }).catch(error => {
        if (!signal.aborted) setPage({ path, results: [], error: errorText(error) });
      });
    }, 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [path]);

  const current = page?.path === path ? page : undefined;
  const results = current?.results ?? [];
  const active = Math.min(index, results.length - 1);
  useEffect(() => { selected.current?.scrollIntoView({ block: 'nearest' }); }, [active, current]);

  function jump({ node_id: node, adapter_id: adapter, thread_id: thread }: Hit) {
    const state = getState();
    if (getCommanderBusy(state)) return;
    const selected = state.selection;
    const same = selected.node === node && selected.adapter === adapter && selected.thread === thread;
    selectCommander({ node, adapter, thread, workspace: same ? selected.workspace : '', intent: 'chat' });
    location.hash = '#commander';
    close();
  }

  return <Modal title={t('globalSearch')} dirty={false} trigger={trigger} close={close}>
    <div class="stack command-palette global-search">
      <input autoFocus role="combobox" maxLength={256} aria-label={t('globalSearch')} placeholder={t('globalSearchHint')}
        aria-expanded="true" aria-controls="search-results" aria-activedescendant={active < 0 ? undefined : 'hit-' + active}
        value={query} onInput={e => setQuery(e.currentTarget.value)}
        onKeyDown={e => {
          if (e.isComposing || e.keyCode === 229 || e.defaultPrevented) return;
          if (e.key === 'Escape') close();
          else if (e.key === 'Enter' && results[active]) jump(results[active]);
          else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && results.length) {
            setIndex((active + (e.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length);
          } else return;
          e.preventDefault();
        }}/>
      <div class="row">
        <select aria-label={t('machine')} value={node} onChange={e => { setNode(e.currentTarget.value); setAdapter(''); }}>
          <option value="">{t('searchAllNodes')}</option>
          {nodes.filter(n => n.adapters.length).map(n => <option key={n.id} value={n.id}>{n.name}</option>)}
        </select>
        <select aria-label={t('engine')} value={adapter} onChange={e => setAdapter(e.currentTarget.value)}>
          <option value="">{t('allAdapters')}</option>
          {Array.from(adapters, ([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select>
      </div>
      <div id="search-results" role="listbox" aria-label={t('globalSearch')}>
        {results.map((hit, i) => <button type="button" role="option" tabIndex={-1} id={'hit-' + i}
          disabled={busy} title={busy ? t('cmdBusy') : undefined} aria-selected={i === active} ref={i === active ? selected : undefined} onClick={() => jump(hit)}>
          <strong>{hit.title || t('untitled')}</strong>
          <small>{[nodes.find(n => n.id === hit.node_id)?.name || hit.node_id, adapters.get(hit.adapter_id) || hit.adapter_id,
            hit.workspace_name].filter(Boolean).join(' · ')}</small>
          <span>{highlight(hit.snippet, q)}</span>
        </button>)}
      </div>
      {path && !results.length && <small role="status">{current ? current.error || t('noMatch') : t('loadingMore')}</small>}
      {!q && <small class="muted">{t('cmdSearchShortcut')}</small>}
    </div>
  </Modal>;
}
