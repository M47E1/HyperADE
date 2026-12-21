import { EXECUTION_POLICIES, POLICY_ERRORS, type ExecutionPolicy, type PolicySupport } from '../../../protocol/ts';
import { t } from '../i18n';

const labels = { default: 'policyDefault', read_only: 'policyRead', workspace_auto: 'policyAuto', full_access: 'policyFull' } as const;
const errors = {
  owner_loopback_required: 'policyOwner', worktree_required_for_auto: 'policyTree', unsupported_policy: 'policyUnsupported',
} as const;

export function policyErrorKey(error: unknown) {
  const code = typeof error === 'string' ? error : (error as { code?: unknown } | null)?.code;
  if (typeof code === 'string' && Object.hasOwn(POLICY_ERRORS, code)) return errors[code as keyof typeof POLICY_ERRORS];
}

type Props = {
  value: ExecutionPolicy; onChange: (policy: ExecutionPolicy) => void;
  policySupport?: Partial<PolicySupport>; canFullAccess: boolean; inWorktree: boolean; disabled?: boolean;
};

export function PolicySelector({ value, onChange, policySupport, canFullAccess, inWorktree, disabled }: Props) {
  return <div class="cmd-policy row wrap" role="group" aria-label={t('policyTitle')}>
    {EXECUTION_POLICIES.map(policy => {
      const mode = policySupport?.[policy] ?? 'unsupported';
      const hint = policy !== 'default' && mode === 'unsupported' ? t('policyUnsupported')
        : policy === 'workspace_auto' && !inWorktree ? t('policyTree')
        : policy === 'full_access' && !canFullAccess ? t('policyOwner') : '';
      return <button key={policy} type="button" class={value === policy ? 'btn primary' : 'btn'} aria-pressed={value === policy}
        title={hint || undefined} disabled={disabled || !!hint} onClick={() => !disabled && !hint && onChange(policy)}>
        {t(labels[policy])}
        {policy === 'read_only' && mode !== 'unsupported' && (mode === 'enforced'
          ? <span class="badge good">{t('policyEnforced')}</span> : <span class="badge warning">{t('policyPromptOnly')}</span>)}
      </button>;
    })}
    {value === 'full_access' && <div class="cmd-policy-alert row" role="alert">
      <strong>{t('policyFullAlert')}</strong>
      <button type="button" class="btn" onClick={() => onChange('default')}>{t('policyReset')}</button>
    </div>}
  </div>;
}
