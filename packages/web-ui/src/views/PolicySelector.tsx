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
  policySupport?: PolicySupport; readOnlyEnforced?: boolean; canFullAccess: boolean; inWorktree: boolean; disabled?: boolean;
};

export function PolicySelector({ value, onChange, policySupport, readOnlyEnforced, canFullAccess, inWorktree, disabled }: Props) {
  const mode = policySupport?.read_only ?? (readOnlyEnforced ? 'enforced' : 'prompt_only');
  return <div class="cmd-policy row wrap" role="group" aria-label={t('policyTitle')}>
    {EXECUTION_POLICIES.map(policy => {
      const hint = policy !== 'default' && policySupport?.[policy] === 'unsupported' ? t('policyUnsupported')
        : policy === 'workspace_auto' && !inWorktree ? t('policyTree')
        : policy === 'full_access' && !canFullAccess ? t('policyOwner') : '';
      return <button key={policy} type="button" class={value === policy ? 'btn primary' : 'btn'} aria-pressed={value === policy}
        title={hint || undefined} disabled={disabled || !!hint} onClick={() => !disabled && !hint && onChange(policy)}>
        {t(labels[policy])}
        {policy === 'read_only' && mode !== 'unsupported' && (mode === 'enforced'
          ? <span class="badge good">ENFORCED</span> : <span class="badge warning">PROMPT-ONLY</span>)}
      </button>;
    })}
    {value === 'full_access' && <div class="cmd-policy-alert row" role="alert">
      <strong>FULL ACCESS</strong>
      <button type="button" class="btn" onClick={() => onChange('default')}>{t('policyReset')}</button>
    </div>}
  </div>;
}
