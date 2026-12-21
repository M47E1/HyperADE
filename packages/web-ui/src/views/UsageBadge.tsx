import { lazy, Suspense } from 'preact/compat';
import { useState } from 'preact/hooks';
import { t, withScope } from '../i18n';
import { Activity } from '../icons';
import { getCommanderBusy, getState, selectCommander, useStore, type ObservedTurn } from '../state';
import type { AgentHealth } from '../types';
import { Modal } from '../ui';

const TaskDigest = lazy(() => withScope('modals', import('./TaskDigest'))
  .catch(() => ({ default: () => <p role="status">{t('moduleError')}</p> })));

function summarize(rows: ObservedTurn[]) {
  const times = rows.flatMap(({ duration_ms: ms }) => ms != null && Number.isFinite(ms) && ms >= 0 ? [ms] : []);
  return {
    turns: rows.length,
    done: rows.filter(row => row.outcome === 'done').length,
    failed: rows.filter(row => row.outcome === 'failed').length,
    average: times.length ? Math.round(times.reduce((sum, ms) => sum + ms, 0) / times.length) : undefined,
  };
}

export function usageStats(usage: ReadonlyMap<string, ObservedTurn>, now = Date.now()) {
  const start = new Date(now);
  const today = start.setHours(0, 0, 0, 0);
  const week = start.setDate(start.getDate() - 6);
  const rows = [...usage.values()].filter(row => row.time >= week && row.time <= now);
  if (!rows.length) return;
  return { today: summarize(rows.filter(row => row.time >= today)), week: summarize(rows) };
}

// A server snapshot may already include the turns seen over SSE. Do not add them.
export function reportedUsage(source: unknown) {
  if (!source || typeof source !== 'object') return;
  const raw = 'usage' in source ? source.usage : 'stats' in source ? source.stats : undefined;
  if (!raw || typeof raw !== 'object') return;
  const turns = (row: unknown) => {
    const count = row && typeof row === 'object' && 'turns' in row ? row.turns : row;
    return typeof count === 'number' && Number.isSafeInteger(count) && count >= 0 ? count : undefined;
  };
  const today = turns('today' in raw ? raw.today : undefined);
  const week = turns('week' in raw ? raw.week : undefined);
  if (today != null && week != null && today <= week) return { today, week };
}

export default function UsageBadge({ health, loaded }: { health?: AgentHealth; loaded?: number } = {}) {
  const [open, setOpen] = useState(false);
  const live = useStore(state => Boolean(state.mesh) && !state.demo && !state.mesh?.demo_mode && !state.switching);
  const busy = !!useStore(getCommanderBusy);
  const mesh = useStore(state => state.mesh);
  const reported = live ? reportedUsage(health) ?? reportedUsage(mesh) : undefined;
  const stats = usageStats(useStore(state => state.usage));
  const counts = reported ? t('usageCounts', reported)
    : stats ? t('usageCounts', { today: stats.today.turns, week: stats.week.turns }) : '';
  const totals = counts ? t(reported ? 'cmdServerTurns' : 'usageLabel', { counts }) : '';
  const fallback = loaded == null ? '' : t('cmdLoadedThreads', { count: loaded });
  const caption = reported || stats ? totals : fallback;
  const metric = reported || stats ? counts : loaded == null ? '' : t('threadCount', { count: loaded });
  const label = live ? t('usageOverview') + (caption ? ' · ' + caption : '') : (totals || t('usageTitle'));
  return <>
    <button type="button" class="war-mini-btn" title={label} aria-label={label} aria-haspopup="dialog"
      onClick={() => setOpen(true)}><Activity/>{live ? t('cmdTaskDigest') : (counts || t('cmdTaskDigest'))}
      {live && metric && <small>{metric}</small>}
    </button>
    {open && <Modal title={t(live ? 'usageOverview' : 'usageTitle')} close={() => setOpen(false)}>
      <div class="stack">
        {live && <Suspense fallback={<p role="status">{t('readingData')}</p>}>
          <TaskDigest busy={busy} onOpen={({ node_id: node, adapter_id: adapter, thread_id: thread }) => {
            const state = getState();
            if (!state.mesh || state.demo || state.mesh.demo_mode || state.switching || getCommanderBusy(state)) return;
            const selected = state.selection;
            const same = selected.node === node && selected.adapter === adapter && selected.thread === thread;
            selectCommander({ node, adapter, thread, workspace: same ? selected.workspace : '', intent: 'chat' });
            setOpen(false);
          }}/>
        </Suspense>}
        {reported && <strong>{totals}</strong>}
        {live && !reported && fallback && <small>{fallback}</small>}
        {live && stats && <strong>{t('usageTitle')}</strong>}
        {!live && !stats && <small class="muted">{t('usageEmpty')}</small>}
        {stats && (['today', 'week'] as const).map(period => {
          const row = stats[period];
          return <div key={period}>
            <strong>{t(period === 'today' ? 'usageToday' : 'usageWeek')}</strong>
            <p>{t('usageTotals', { turns: row.turns, done: row.done, failed: row.failed })}</p>
            {row.average != null && <small>{t('usageAverage', { ms: t('usageMs', { ms: row.average }) })}</small>}
          </div>;
        })}
      </div>
    </Modal>}
  </>;
}
