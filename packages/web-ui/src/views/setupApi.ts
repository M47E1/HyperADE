import { lookup, t, withScope, type Key } from '../i18n';
import { ApiError, apiFetch, errorText } from '../api';
import type { AgentTarget, ExtensionEntry, MeshState, OnboardingQrResponse, ProbeStatus } from '../types';
import type { PairedPeer } from '../state';

export type Diagnostic = {
  id: string; display_name: string; group: 'core' | 'optional' | 'custom';
  status: ProbeStatus;
  executable_found: boolean; hint: string; install_cmd: string; login_cmd: string;
  reason_code?: string; reason_text?: string;
  executable_path?: string; probe_latency_ms?: number; probed_at?: string;
};
type CustomAcp = { id: string; display_name: string; command: string };
export type AgentSetup = { diagnostics: Diagnostic[]; custom_acp: CustomAcp[]; adapter_paths: Record<string, string> };
export type SetupState = AgentSetup & {
  ext_dirs: string[]; fixed_ext_dirs?: string[];
  extensions: { hub: ExtensionEntry[]; node: ExtensionEntry[] }; error?: string;
  wsl_running?: string[];
};
export type FirewallReport = {
  supported: boolean;
  status: 'allowed' | 'blocked' | 'missing' | 'unknown' | 'not_applicable' | string;
  detail?: string; hint?: string;
};
export type HostNode = {
  enabled: boolean; running: boolean; tailscale_available: boolean; tailscale_ip: string | null; port: number;
  public_key: string | null; fingerprint: string | null; node_id: string | null; name: string | null;
  active_code?: { code: string; expires_in: number; challenge_id: string }; error?: string;
  error_code?: string; error_port?: number;
  pending_challenge_id?: string; pair_receipt?: PairedPeer;
};

function post<T>(path: string, payload: object, signal?: AbortSignal) {
  return apiFetch<T>(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal });
}
const agentRoot = (node: string) => '/api/nodes/' + encodeURIComponent(node) + '/agents/';
export type Probe = { reason_code?: string; probe_status: Exclude<ProbeStatus, 'unverified'>; latency_ms: number; message: string };
export const probeAgent = ({ node, adapter }: AgentTarget, signal?: AbortSignal) =>
  post<Probe>(agentRoot(node) + encodeURIComponent(adapter) + '/probe', {}, signal);
export function readAgentSetup(node: string, signal?: AbortSignal) {
  const request = apiFetch<AgentSetup>(agentRoot(node) + 'setup', { signal });
  // The manager can open from a modal without visiting Settings first.
  return lookup('cliNotFound') ? request : withScope('settings', request);
}
export const rescanNode = (node: string) => post(agentRoot(node) + 'rescan', {});
export const changeAgentPath = (node: string, adapter_id: string, path: string | null) =>
  post<Probe>(agentRoot(node) + 'path', { adapter_id, path });
export const changeNodeAcp = (node: string, payload: (CustomAcp & { action: 'add'; args: string[]; test_first: true }) |
  { action: 'remove'; id: string }) => post<AgentSetup>(agentRoot(node) + 'custom-acp', payload);
export const readSetup = (signal?: AbortSignal) => apiFetch<SetupState>('/api/setup/state', { signal, cache: 'no-store' });

export type LanSecurityPolicy = {
  require_encryption: boolean; lan_pair_cidrs: string[]; crypto_available: boolean;
};
const lanSecurity = '/api/setup/lan-security';
export const readLanSecurity = (signal?: AbortSignal) =>
  apiFetch<LanSecurityPolicy>(lanSecurity, { method: 'GET', signal, cache: 'no-store' });
export function writeLanSecurity({ require_encryption, lan_pair_cidrs }: Partial<Omit<LanSecurityPolicy, 'crypto_available'>>) {
  return apiFetch<LanSecurityPolicy>(lanSecurity, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ require_encryption, lan_pair_cidrs }),
  });
}

export async function readFirewall(signal?: AbortSignal) {
  const report = await apiFetch<FirewallReport>('/api/setup/firewall', { method: 'GET', signal, cache: 'no-store' });
  if (typeof report?.supported !== 'boolean' || typeof report.status !== 'string' ||
      (report.detail !== undefined && typeof report.detail !== 'string') ||
      (report.hint !== undefined && typeof report.hint !== 'string')) {
    throw new Error(t('firewallInvalid'));
  }
  return report;
}
export const rescanSetup = () => post<{ diagnostics: Diagnostic[]; mesh: MeshState }>('/api/setup/rescan', {});
export const changeAcp = (payload: ({ action: 'add'; args: string[] } & CustomAcp) | { action: 'remove'; id: string }) =>
  post<SetupState & { mesh: MeshState }>('/api/setup/custom-acp', payload);
export const changeExtDir = (action: 'add' | 'remove', path: string) =>
  post<SetupState>('/api/setup/ext-dirs', { action, path });
export const readHostNode = (signal?: AbortSignal) => apiFetch<HostNode>('/api/mesh/host-node', { signal, cache: 'no-store' });
export const changeHostNode = (action: 'enable' | 'code' | 'disable') =>
  post<HostNode>('/api/mesh/host-node/' + action, {});
export const changeMobileAccess = (enabled: boolean) =>
  post<OnboardingQrResponse>('/api/onboarding/mobile-access', { enabled });

export async function exitDemo() {
  const { changeDemo, getState } = await import('./demoSwitch');
  // A stale QR or setup view must never toggle a live gateway back into demo.
  if (!getState().demo) return;
  await changeDemo();
  const { demo, modeError } = getState();
  if (demo) throw new Error(modeError || t('modeFailed'));
}

type CloudflareFields = { hostname: string; port: number; issuer: string; aud: string; owner_email: string };
export type CloudflareState = {
  config: CloudflareFields & { enabled: boolean };
  token_configured: boolean; tunnel_id_prefix: string | null;
  listener_running: boolean; demo_mode: boolean; url?: string; svg?: string; error?: string;
  runtime: {
    running: boolean; ready: boolean; ready_connections: number; tier: string | null; attempts: number;
    last_error: string | null; cloudflared_found: boolean; cloudflared_version: string | null; install_cmd: string;
  };
};
const cloudflare = '/api/onboarding/cloudflare';
export const readCloudflare = (signal?: AbortSignal) => apiFetch<CloudflareState>(cloudflare, { signal });
export const saveCloudflare = (payload: CloudflareFields & { start?: boolean; token?: string }) =>
  post<CloudflareState>(cloudflare + '/config', payload);
export const toggleCloudflare = (enabled: boolean) => post<CloudflareState>(cloudflare + '/toggle', { enabled });
export const rescanCloudflare = () => post<CloudflareState>(cloudflare + '/rescan', {});

export function parseAcpCommand(raw: string) {
  // Accept a quoted executable path but never shell syntax or shell expansion.
  const match = /^(?:"([^"]+)"|([^"\s]+))(?:\s+(.*))?$/.exec(raw.trim());
  if (!match || match[3]?.includes('"')) throw new Error(t('invalidCommand'));
  const command = match[1] || match[2], args = match[3]?.split(/\s+/) ?? [];
  if (!/^[\w.:/\\+@ -]+$/.test(command) || args.some(arg => !/^[\w.:/@+\[\]\\=-]+$/.test(arg))) {
    throw new Error(t('shellSyntax'));
  }
  return { command, args };
}

const diagnosticMessages = new Map<string, Key>([
  ['not_in_path', 'cliNotFound'], ['path_unavailable', 'cliPathUnavailable'],
  ['unsafe_permissions', 'cliUnsafe'], ['shim_skipped', 'cliShimSkipped'],
  ['adapter_unavailable', 'cliAdapterUnavailable'], ['timeout', 'cliTimeout'],
  ['nonzero_exit', 'cliNonzeroExit'], ['probe_failed', 'cliProbeFailed'],
]);

export function diagnosticReason(item: Partial<Diagnostic>) {
  if (item.status === 'needs_login') return item.login_cmd
    ? t('cliLoginCommand', { cmd: item.login_cmd }) : t('cliLoginTarget');
  const key = item.reason_code && diagnosticMessages.get(item.reason_code);
  if (key) return t(key);
  if (item.status === 'error') return t('cliProbeFailed');
  if (item.status === 'not_installed') return t('cliNotFound');
  if (item.status === 'unverified') return t('checking');
  if (item.status === 'ready') return t('connected');
  return item.reason_text || item.hint;
}

const setupMessages = new Map<string, Key>([
  ['unsafe_directory', 'localAbsoluteDirectory'],
  ['local_setup_only', 'manageLocal'], ['unsafe_executable', 'localExe'],
  ['adapter_busy', 'busyAgent'], ['agent_config_write_failed', 'saveAgentError'], ['conflict', 'duplicateId'],
]);

export function setupError(error: unknown) {
  const code = error instanceof ApiError ? error.code : error;
  const key = typeof code === 'string' && setupMessages.get(code);
  return (key && lookup(key)) || (typeof error === 'string' ? error : errorText(error));
}
