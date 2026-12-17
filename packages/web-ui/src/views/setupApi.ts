import type { Discovery, PairRequest, PairResponse, UnpairResponse } from '../types';
import { t as tx } from '../i18n/settings';
import { apiFetch } from '../api';
import type { AgentTarget, ExtensionEntry, MeshState, OnboardingQrResponse, ProbeStatus } from '../types';
import type { PairedPeer } from '../state';

export type Diagnostic = {
  id: string; display_name: string; group: 'core' | 'optional' | 'custom';
  status: ProbeStatus;
  executable_found: boolean; hint: string; install_cmd: string; login_cmd: string;
  executable_path?: string; probe_latency_ms?: number; probed_at?: string;
};
type CustomAcp = { id: string; display_name: string; command: string };
export type AgentSetup = { diagnostics: Diagnostic[]; custom_acp: CustomAcp[]; adapter_paths: Record<string, string> };
export type SetupState = AgentSetup & {
  ext_dirs: string[]; fixed_ext_dirs?: string[];
  extensions: { hub: ExtensionEntry[]; node: ExtensionEntry[] }; error?: string;
};
export type HostNode = {
  enabled: boolean; running: boolean; tailscale_available: boolean; tailscale_ip: string | null; port: number;
  public_key: string | null; fingerprint: string | null; node_id: string | null; name: string | null;
  active_code?: { code: string; expires_in: number; challenge_id: string }; error?: string;
  pending_challenge_id?: string; pair_receipt?: PairedPeer;
};

function post<T>(path: string, payload: object, signal?: AbortSignal) {
  return apiFetch<T>(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal });
}
const agentRoot = (node: string) => '/api/nodes/' + encodeURIComponent(node) + '/agents/';
type Probe = { probe_status: Exclude<ProbeStatus, 'unverified'>; latency_ms: number; message: string };
export const probeAgent = ({ node, adapter }: AgentTarget, signal?: AbortSignal) =>
  post<Probe>(agentRoot(node) + encodeURIComponent(adapter) + '/probe', {}, signal);
export const readAgentSetup = (node: string, signal?: AbortSignal) => apiFetch<AgentSetup>(agentRoot(node) + 'setup', { signal });
export const rescanNode = (node: string) => post(agentRoot(node) + 'rescan', {});
export const changeAgentPath = (node: string, adapter_id: string, path: string | null) =>
  post<Probe>(agentRoot(node) + 'path', { adapter_id, path });
export const changeNodeAcp = (node: string, payload: (CustomAcp & { action: 'add'; args: string[]; test_first: true }) |
  { action: 'remove'; id: string }) => post<AgentSetup>(agentRoot(node) + 'custom-acp', payload);
export const readSetup = (signal?: AbortSignal) => apiFetch<SetupState>('/api/setup/state', { signal });
export const rescanSetup = () => post<{ diagnostics: Diagnostic[]; mesh: MeshState }>('/api/setup/rescan', {});
export const changeAcp = (payload: ({ action: 'add'; args: string[] } & CustomAcp) | { action: 'remove'; id: string }) =>
  post<SetupState & { mesh: MeshState }>('/api/setup/custom-acp', payload);
export const changeExtDir = (action: 'add' | 'remove', path: string) =>
  post<SetupState>('/api/setup/ext-dirs', { action, path });
export const readHostNode = (signal?: AbortSignal) => apiFetch<HostNode>('/api/mesh/host-node', { signal });
export const changeHostNode = (action: 'enable' | 'code' | 'disable') =>
  post<HostNode>('/api/mesh/host-node/' + action, {});
export const changeMobileAccess = (enabled: boolean) =>
  post<OnboardingQrResponse>('/api/onboarding/mobile-access', { enabled });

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
  if (!match || match[3]?.includes('"')) throw new Error(tx('setup.errCommandRequired'));
  const command = match[1] || match[2], args = match[3]?.split(/\s+/) ?? [];
  if (!/^[\w.:/\\+@ -]+$/.test(command) || args.some(arg => !/^[\w.:/@+\[\]\\=-]+$/.test(arg))) {
    throw new Error(tx('setup.errUnsafeCommand'));
  }
  return { command, args };
}

export function setupError(error: string) {
  if (error === 'local_setup_only') return tx('setup.errLocalSetupOnly');
  if (error === 'unsafe_executable') return tx('setup.errUnsafeExecutable');
  if (error === 'adapter_busy') return tx('setup.errAdapterBusy');
  if (error === 'agent_config_write_failed') return tx('setup.errConfigWriteFailed');
  if (error === 'conflict') return tx('setup.errConflict');
  return error;
}

export const discoverMesh = (signal?: AbortSignal) => apiFetch<Discovery>('/api/mesh/discover', { signal });
export const pairPeer = (payload: PairRequest) => post<PairResponse>('/api/mesh/pair', payload);
export const unpairPeer = (node_id: string) => post<UnpairResponse>('/api/mesh/unpair', { node_id });
export const readOnboardingQr = (host?: string, signal?: AbortSignal) =>
  apiFetch<OnboardingQrResponse>(`/api/onboarding/qr${host?.trim() ? `?${new URLSearchParams({ host: host.trim() })}` : ''}`, { signal });
