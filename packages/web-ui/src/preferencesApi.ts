import { apiFetch, post } from './api';
import { t } from './i18n/settings';
import type { NotifyConfig, NotifyTestResponse, ThemeUploadKind, ThemeUploadResponse } from './types';

export const readNotifyConfig = (signal?: AbortSignal) => apiFetch<NotifyConfig>('/api/notify/config', { signal });
export const writeNotifyConfig = (patch: Record<string, unknown>) => post<NotifyConfig>('/api/notify/config', patch);
export const testNotify = (channelId?: string) =>
  post<NotifyTestResponse>('/api/notify/test', channelId ? { channel_id: channelId } : {});

export function uploadTheme(kind: ThemeUploadKind, file: File, node?: string) {
  if (!file.size || !/^image\/(?:png|jpeg|webp)$/.test(file.type)) throw new Error(t('api.invalidImageType'));
  const headers: Record<string, string> = {
    'Content-Type': file.type,
    'X-HyperADE-Filename': encodeURIComponent(file.name),
    'X-HyperADE-Theme-Kind': kind,
  };
  if (node !== undefined) headers['X-HyperADE-Node-Id'] = node;
  return apiFetch<ThemeUploadResponse>('/api/theme/upload', { method: 'POST', headers, body: file });
}
