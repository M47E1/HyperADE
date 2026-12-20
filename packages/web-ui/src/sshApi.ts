import { ApiError, apiFetch, errorText, post, segment } from './api';
import { lookup, type Key } from './i18n';

export const SSH_ROOT = '/api/mesh/ssh';

export interface SshHostInput {
  name?: string;
  host: string;
  user?: string;
  port?: string | number;
}

export interface SshHostPayload {
  host: string;
  port?: number;
  user?: string;
  name?: string;
  accept_new_host_key?: boolean;
}

export interface SshNodeEntry {
  id: string;
  name: string;
  host: string;
  user?: string;
  port?: number;
  transport: 'ssh';
  online: boolean;
  error: string | null;
}

export interface SshProbeResult {
  ok: boolean;
  python_version: number[];
}

export interface SshRemoveResult {
  removed: boolean;
  node_id: string;
  cleanup_remote: boolean;
}

export const SSH_ERROR_KEYS: Readonly<Record<string, Key>> = {
  unknown_host_key: 'sshErrHostKey',
  ssh_auth_required: 'sshErrAuth',
  remote_python_too_old: 'sshErrPython',
  ssh_extra_forwarding: 'sshErrForwarding',
  ssh_unavailable: 'sshErrUnavailable',
  ssh_builder_unavailable: 'sshErrBuilder',
  ssh_probe_failed: 'sshErrProbe',
  ssh_config_failed: 'sshErrConfig',
  ssh_bootstrap_failed: 'sshErrBootstrap',
  ssh_checksum_mismatch: 'sshErrChecksum',
  ssh_agent_failed: 'sshErrAgent',
  ssh_agent_busy: 'sshErrBusy',
  ssh_forward_failed: 'sshErrForward',
  ssh_connect_failed: 'sshErrConnect',
  ssh_disconnected: 'sshErrDisconnected',
  ssh_connecting: 'sshErrConnecting',
  ssh_cleanup_failed: 'sshErrCleanup',
  ssh_registry_unavailable: 'sshErrRegistry',
  ssh_registry_full: 'sshErrRegistryFull',
  ssh_stopped: 'sshErrStopped',
  node_id_already_registered: 'sshErrDuplicate',
  setup_disabled_in_demo: 'sshErrDemo',
  local_setup_only: 'manageLocal',
  ssh_invalid_host: 'sshErrHost',
  ssh_invalid_port: 'sshErrPort',
  ssh_invalid_name: 'sshErrName',
  ssh_user_conflict: 'sshErrUserConflict',
  invalid_request: 'sshErrInvalid',
};

function invalid(code: string): never {
  throw new ApiError(400, code, code);
}

export function normalizeSshPayload(
  input: SshHostInput,
  options: { requireName?: boolean; acceptNewHostKey?: boolean } = {},
): SshHostPayload {
  const host = input.host.trim();
  if (!host || host.length > 253 || host.startsWith('-') || /\s/.test(host)) {
    invalid('ssh_invalid_host');
  }
  const payload: SshHostPayload = { host };
  const rawPort = typeof input.port === 'string' ? input.port.trim() : input.port;
  if (rawPort !== undefined && rawPort !== '') {
    if (typeof rawPort !== 'number' && (typeof rawPort !== 'string' || !/^[0-9]{1,5}$/.test(rawPort))) {
      invalid('ssh_invalid_port');
    }
    const port = Number(rawPort);
    if (!Number.isInteger(port) || port < 1 || port > 65535) invalid('ssh_invalid_port');
    payload.port = port;
  }
  const user = (input.user ?? '').trim();
  if (user) {
    if (host.includes('@')) invalid('ssh_user_conflict');
    payload.user = user;
  }
  const name = (input.name ?? '').trim();
  if (options.requireName && !name) invalid('ssh_invalid_name');
  if (name) payload.name = name;
  if (options.acceptNewHostKey === true) payload.accept_new_host_key = true;
  return payload;
}

export function formatSshError(error: unknown): string {
  const code = error instanceof ApiError ? error.code : typeof error === 'string' ? error : undefined;
  const key = typeof code === 'string' && Object.hasOwn(SSH_ERROR_KEYS, code) ? SSH_ERROR_KEYS[code] : undefined;
  return (key && lookup(key)) || (typeof error === 'string' ? error : errorText(error));
}

export const listSshNodes = (signal?: AbortSignal) =>
  apiFetch<{ nodes: SshNodeEntry[] }>(SSH_ROOT, { signal });

export const listSshConfigHosts = (signal?: AbortSignal) =>
  apiFetch<{ hosts: string[] }>(SSH_ROOT + '/config-hosts', { signal });

export const probeSshNode = (payload: SshHostPayload, signal?: AbortSignal) =>
  post<SshProbeResult>(SSH_ROOT + '/probe', payload, signal);

export const connectSshNode = (payload: SshHostPayload & { name: string }, signal?: AbortSignal) =>
  post<SshNodeEntry>(SSH_ROOT, payload, signal);

export const reconnectSshNode = (id: string) =>
  post<SshNodeEntry>(`${SSH_ROOT}/${segment(id)}/reconnect`, {});

export const removeSshNode = (id: string, cleanupRemote = false) =>
  apiFetch<SshRemoveResult>(`${SSH_ROOT}/${segment(id)}?cleanup_remote=${cleanupRemote ? '1' : '0'}`, {
    method: 'DELETE',
  });
