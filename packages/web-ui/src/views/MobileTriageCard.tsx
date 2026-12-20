import { t } from '../i18n';
import { setInboxPending } from '../state';
import { Notice } from '../uiCore';
import { useDecisionInbox } from './DecisionInbox';
import './mobileTriage.css';

export function MobileTriageCard({ localSetup }: { localSetup: boolean }) {
  const { items, count, error, card, refresh } = useDecisionInbox({ localSetup, triage: true, onCount: setInboxPending });
  if (!items.length && !error) return null;
  return <section class="mobile-triage stack">
    <div class="row spread">
      <strong class="badge warning">{count == null ? t('inboxTitle') : t('inboxPending', { count })}</strong>
      {refresh}
    </div>
    {error && <Notice error>{error}</Notice>}
    {items.length > 0 && card(items[0])}
  </section>;
}
