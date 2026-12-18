import { useState } from 'preact/hooks';
import { t } from '../i18n';
import { Activity } from '../icons';
import { useStore, type ObservedTurn } from '../state';
import { Modal } from '../ui';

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

export default function UsageBadge() {
  const [open, setOpen] = useState(false);
  const stats = usageStats(useStore(state => state.usage));
  const counts = stats ? t('usageCounts', { today: stats.today.turns, week: stats.week.turns }) : t('usageMissing');
  const label = t('usageLabel', { counts });
  return <>
    <button type="button" class="chip" title={label} aria-label={label} aria-haspopup="dialog"
      onClick={() => setOpen(true)}><Activity/>{counts}</button>
    {open && <Modal title={t('usageTitle')} close={() => setOpen(false)}>
      <div class="stack">
        {(['today', 'week'] as const).map(period => {
          const row = stats?.[period];
          return <div key={period}>
            <strong>{t(period === 'today' ? 'usageToday' : 'usageWeek')}</strong>
            <p>{row ? t('usageTotals', { turns: row.turns, done: row.done, failed: row.failed }) : t('usageMissing')}</p>
            <small>{t('usageAverage', { ms: row?.average == null ? t('usageMissing') : t('usageMs', { ms: row.average }) })}</small>
          </div>;
        })}
      </div>
    </Modal>}
  </>;
}
