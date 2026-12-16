import { apiFetch } from '../api';
import type { ExtensionEntry, MeshState, OnboardingQrResponse } from '../types';

export type Diagnostic = {
  id: string; display_name: string; group: 'core' | 'optional' | 'custom';
  status: 'ready' | 'not_installed' | 'needs_login' | 'unavailable';
  executable_found: boolean; hint: string; install_cmd: string; login_cmd: string;
};
type CustomAcp = { id: string; display_name: string; command: string };
export type SetupState = {
  diagnostics: Diagnostic[]; custom_acp: CustomAcp[]; ext_dirs: string[]; fixed_ext_dirs?: string[];
  extensions: { hub: ExtensionEntry[]; node: ExtensionEntry[] }; error?: string;
};
export type HostNode = {
  enabled: boolean; running: boolean; tailscale_available: boolean; tailscale_ip: string | null; port: number;
  public_key: string | null; fingerprint: string | null; node_id: string | null; name: string | null;
  active_code?: { code: string; expires_in: number }; error?: string;
};

function post<T>(path: string, payload: object) {
  return apiFetch<T>(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
}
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

export function parseAcpCommand(raw: string) {
  // Accept a quoted executable path but never shell syntax or shell expansion.
  const match = /^(?:"([^"]+)"|([^"\s]+))(?:\s+(.*))?$/.exec(raw.trim());
  if (!match || match[3]?.includes('"')) throw new Error('请填写程序和参数；带空格的程序路径请用双引号括起来。');
  const command = match[1] || match[2], args = match[3]?.split(/\s+/) ?? [];
  if (!/^[\w.:/\\+@ -]+$/.test(command) || args.some(arg => !/^[\w.:/@+\[\]\\=-]+$/.test(arg))) {
    throw new Error('程序和参数中不能包含命令连接符或展开符。');
  }
  return { command, args };
}

export function setupError(error: string) {
  return error === 'local_setup_only' ? '请在网关所在电脑上打开 HyperADE，再修改本机接入设置。' : error;
}
