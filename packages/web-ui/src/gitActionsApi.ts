import { agentPath, apiFetch, post } from './api';
import { t } from './i18n';
import type { AgentTarget } from './types';

export type PrStatus = { available: boolean; authenticated: boolean };
export const PUSH_REMOTE = 'origin';

export function gitActions(target: AgentTarget, workspace_id: string) {
  const base = agentPath(target) + '/git/';
  async function write(action: string, fields = {}) {
    const result = await post<{ ok: boolean; checkpoint_id?: string; branch?: string; remote?: string }>(
      base + action, { workspace_id, ...fields });
    if (!result?.ok) throw new Error(t('diffAck'));
    return result;
  }
  return {
    stage: (paths: string[] | '*') => write('stage', { paths }),
    unstage: (paths: string[] | '*') => write('unstage', { paths }),
    discard: async (path: string) => {
      const result = await write('discard', { paths: [path] });
      if (!result.checkpoint_id) throw new Error(t('diffAck'));
      return result.checkpoint_id;
    },
    undo: (checkpoint_id: string) => write('discard/undo', { checkpoint_id }),
    commit: (message: string) => write('commit', { message }),
    merge: (source_branch: string, target_branch: string) => write('merge', { source_branch, target_branch }),
    abort: (source_branch: string) => write('merge/abort', { source_branch }),
    push: (expected_branch: string) => write('push', { remote: PUSH_REMOTE, expected_branch }),
    status: (signal: AbortSignal) => apiFetch<PrStatus>(
      base + 'pr/status?' + new URLSearchParams({ workspace_id }), { signal }),
    pr: async (title: string, body: string, draft: boolean, expected_branch: string) => {
      const result = await post<{ url: string; number: number }>(base + 'pr', { workspace_id, title, body, draft, expected_branch });
      if (!/^https:\/\/[\w.-]+\/[\w.-]+\/[\w.-]+\/pull\/[1-9]\d*$/.test(result?.url)) throw new Error(t('diffAck'));
      return result.url;
    },
  };
}
