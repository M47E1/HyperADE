import { stageExtensionPrompt } from './extensionsApi';
import type { Key } from './i18n';
import { isAvailableAgent } from './onboarding';
import { getState, selectCommander, type KnownNode } from './state';
import type { AdapterId, MeshState, NotifyChannelType } from './types';

export type ClientOs = 'windows' | 'mac' | 'linux';
export type AgentParseResult<T> = { ok: true; values: T } | { ok: false; errorKey: Key };

export interface LocalAgentTarget {
  nodeId: string;
  adapterId: AdapterId;
}

export interface CloudflareAgentValues {
  hostname?: string;
  port?: string;
  issuer?: string;
  aud?: string;
  owner_email?: string;
  token?: string;
}

export interface NotifyAgentValues {
  type: NotifyChannelType;
  label: string;
  endpoint: string;
  secret: string;
  extra: string;
  allowHttp: boolean;
}

export interface SshAgentValues {
  host: string;
  port?: string;
  user?: string;
  name: string;
}

const DEFAULT_AGENT_KEY = 'hyperade-default-agent';
const NOTIFY_TYPES: ReadonlySet<NotifyChannelType> = new Set([
  'feishu', 'dingtalk', 'wecom', 'telegram', 'bark', 'ntfy', 'webhook',
]);

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function tryParseObject(text: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(text);
    return isPlainObject(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

export function parseAgentConfigJson(raw: string): Record<string, unknown> | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;

  const fencePattern = /```(?:json)?\s*([\s\S]*?)```/gi;
  let match: RegExpExecArray | null;
  while ((match = fencePattern.exec(trimmed)) !== null) {
    const parsed = tryParseObject(match[1].trim());
    if (parsed) return parsed;
  }

  const direct = tryParseObject(trimmed);
  if (direct) return direct;

  const first = trimmed.indexOf('{');
  const last = trimmed.lastIndexOf('}');
  if (first >= 0 && last > first) {
    const extracted = tryParseObject(trimmed.slice(first, last + 1));
    if (extracted) return extracted;
  }
  return null;
}

export async function copyAgentText(text: string): Promise<boolean> {
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall back to execCommand below.
  }
  try {
    if (typeof document !== 'undefined' && typeof document.createElement === 'function' && document.body) {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.readOnly = true;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      ta.style.pointerEvents = 'none';
      document.body.appendChild(ta);
      ta.focus?.();
      ta.select?.();
      const ok = Boolean(document.execCommand?.('copy'));
      ta.remove?.();
      return ok;
    }
  } catch {
    // Clipboard unavailable.
  }
  return false;
}

export async function readClipboardText(): Promise<string | null> {
  try {
    if (globalThis.navigator?.clipboard?.readText) {
      const text = await globalThis.navigator.clipboard.readText();
      if (typeof text === 'string' && text.trim()) return text;
    }
  } catch {
    // Caller expands manual paste fallback.
  }
  return null;
}

export function detectClientOs(): ClientOs {
  const ua = typeof globalThis.navigator?.userAgent === 'string' ? globalThis.navigator.userAgent : '';
  const platform = typeof globalThis.navigator?.platform === 'string' ? globalThis.navigator.platform : '';
  const combined = `${ua} ${platform}`.toLowerCase();
  if (combined.includes('win')) return 'windows';
  if (/mac|darwin|iphone|ipad/.test(combined)) return 'mac';
  return 'linux';
}

function readPreferredAgent(): string | null {
  try {
    const value = globalThis.localStorage?.getItem(DEFAULT_AGENT_KEY)?.trim();
    return value || null;
  } catch {
    return null;
  }
}

export function findOnlineLocalAgent(
  nodes: readonly KnownNode[],
  mesh?: MeshState,
): LocalAgentTarget | null {
  if (!Array.isArray(nodes) || !nodes.length) return null;
  const selfId = mesh?.self?.id;
  const localNode = nodes.find(node => (selfId && node.id === selfId) || node.transport === 'loopback')
    ?? nodes.find(node => node.online !== false);
  if (!localNode || localNode.online === false) return null;

  const usable = (localNode.adapters ?? []).filter(isAvailableAgent);
  if (!usable.length) return null;

  const preferred = readPreferredAgent();
  if (preferred) {
    const match = usable.find((adapter: { id: AdapterId }) => adapter.id === preferred);
    if (match) return { nodeId: localNode.id, adapterId: match.id };
  }
  return { nodeId: localNode.id, adapterId: usable[0].id };
}

export function getOnlineLocalAgent(): LocalAgentTarget | null {
  const state = getState();
  return findOnlineLocalAgent(state.nodes, state.mesh);
}

export function dispatchPromptToLocalAgent(prompt: string): boolean {
  const cleanPrompt = prompt.trim();
  if (!cleanPrompt) return false;
  const state = getState();
  const target = findOnlineLocalAgent(state.nodes, state.mesh);
  if (!target) return false;
  stageExtensionPrompt(state.epoch, cleanPrompt);
  selectCommander({ node: target.nodeId, adapter: target.adapterId, workspace: '', thread: '' });
  if (typeof location !== 'undefined') location.hash = '#commander';
  return true;
}

function validPort(value: unknown, min: number, max: number): number | null {
  if (typeof value === 'number') {
    return Number.isInteger(value) && value >= min && value <= max ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!/^\d{1,5}$/.test(trimmed)) return null;
    const parsed = Number(trimmed);
    return Number.isInteger(parsed) && parsed >= min && parsed <= max ? parsed : null;
  }
  return null;
}

function readOptionalString(
  obj: Record<string, unknown>,
  keys: readonly string[],
): { present: boolean; ok: true; value: string } | { present: true; ok: false } {
  for (const key of keys) {
    if (!Object.hasOwn(obj, key)) continue;
    const raw = obj[key];
    if (raw === undefined || raw === null) continue;
    if (typeof raw !== 'string') return { present: true, ok: false };
    return { present: true, ok: true, value: raw.trim() };
  }
  return { present: false, ok: true, value: '' };
}

function isHttpUrl(value: string): boolean {
  return /^https?:\/\/\S+$/i.test(value);
}

export function buildCloudflareAgentPrompt(opts: {
  localPort?: number | string;
  hostname?: string;
  cloudflaredFound?: boolean;
  os?: ClientOs;
}): string {
  const port = validPort(opts.localPort, 1024, 65535) ?? 18091;
  const os = opts.os ?? detectClientOs();
  const hostname = opts.hostname?.trim();
  const lines: string[] = [
    'Help me configure Cloudflare Tunnel + Cloudflare Access for secure mobile access to HyperADE.',
    '',
    'Environment & security rules:',
    `- The isolated loopback target MUST be http://127.0.0.1:${port} (NEVER point the tunnel to the main HyperADE gateway port such as 18089).`,
  ];
  if (hostname) {
    lines.push(`- Target public hostname: ${hostname}`);
  }
  if (opts.cloudflaredFound === true) {
    lines.push('- cloudflared is already installed on this machine; no installation step is needed.');
  } else if (opts.cloudflaredFound === false) {
    const installHint = os === 'windows'
      ? 'Install cloudflared (2025.4.0+) first: `winget install --id Cloudflare.cloudflared -e`'
      : os === 'mac'
        ? 'Install cloudflared (2025.4.0+) first: `brew install cloudflared`'
        : 'Install cloudflared (2025.4.0+) first from the official Cloudflare Linux package repository.';
    lines.push(`- cloudflared was not detected yet: ${installHint}`);
  }
  lines.push(
    '',
    'Steps to complete:',
    `1. In Cloudflare Zero Trust -> Networks -> Tunnels, create a Tunnel, save its Tunnel Token, and route the Public Hostname to http://127.0.0.1:${port}.`,
    '2. In Zero Trust -> Access -> Applications, create a Self-Hosted Application for the same hostname, enable Email One-Time PIN, allow only my email, and copy the Team domain and Application AUD.',
    '3. Guide me step by step (or verify the values). Once ready, reply with ONLY the standard JSON below so I can paste it straight into HyperADE:',
    '',
    '```json',
    JSON.stringify({
      public_hostname: hostname || 'mobile.example.com',
      local_port: port,
      team_domain: 'your-team.cloudflareaccess.com',
      aud: 'your-application-aud',
      tunnel_token: 'your-tunnel-token',
      allowed_email: 'you@example.com',
    }),
    '```',
  );
  return lines.join('\n');
}

export function parseCloudflareAgentConfig(raw: string): AgentParseResult<CloudflareAgentValues> {
  const obj = parseAgentConfigJson(raw);
  if (!obj) return { ok: false, errorKey: 'arParseInvalidJson' };

  const values: CloudflareAgentValues = {};
  const stringSpecs: readonly [keyof Omit<CloudflareAgentValues, 'port'>, readonly string[]][] = [
    ['hostname', ['public_hostname', 'hostname']],
    ['issuer', ['team_domain', 'issuer']],
    ['aud', ['aud', 'audience']],
    ['owner_email', ['allowed_email', 'owner_email', 'email']],
    ['token', ['tunnel_token', 'token']],
  ];

  for (const [targetKey, aliases] of stringSpecs) {
    const field = readOptionalString(obj, aliases);
    if (!field.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
    if (field.present && field.value) values[targetKey] = field.value;
  }

  for (const portKey of ['local_port', 'port']) {
    if (!Object.hasOwn(obj, portKey)) continue;
    const rawPort = obj[portKey];
    if (rawPort === undefined || rawPort === null || rawPort === '') continue;
    const parsed = validPort(rawPort, 1024, 65535);
    if (parsed === null) return { ok: false, errorKey: 'arParseBadPort' };
    values.port = String(parsed);
    break;
  }

  if (!Object.keys(values).length) return { ok: false, errorKey: 'arParseNoFields' };
  return { ok: true, values };
}

const NOTIFY_PROMPTS: Readonly<Record<NotifyChannelType, { guide: string; sample: string }>> = {
  feishu: {
    guide: 'In Feishu group settings -> Bots -> Add Custom Bot, copy the webhook URL (and optional signing secret if enabled).',
    sample: '{"type":"feishu","label":"Feishu Alerts","webhook_url":"https://open.feishu.cn/open-apis/bot/v2/hook/...","secret":""}',
  },
  dingtalk: {
    guide: 'In DingTalk group settings -> Group Assistant -> Add Custom Bot, copy the webhook URL and optional signing secret.',
    sample: '{"type":"dingtalk","label":"DingTalk Alerts","webhook_url":"https://oapi.dingtalk.com/robot/send?access_token=...","secret":""}',
  },
  wecom: {
    guide: 'In WeCom group settings -> Group Bots -> Add Bot, copy the webhook URL.',
    sample: '{"type":"wecom","label":"WeCom Alerts","webhook_url":"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."}',
  },
  telegram: {
    guide: 'Create a bot via @BotFather to get bot_token, and obtain your target chat_id (leave api_base empty for the official endpoint).',
    sample: '{"type":"telegram","label":"Telegram Alerts","bot_token":"123456:ABC...","chat_id":"123456789","api_base":""}',
  },
  bark: {
    guide: 'Open Bark on iOS and copy your server_url (default https://api.day.app) and device_key.',
    sample: '{"type":"bark","label":"My iPhone Bark","server_url":"https://api.day.app","device_key":"your-device-key"}',
  },
  ntfy: {
    guide: 'Choose an ntfy server_url (such as https://ntfy.sh or self-hosted) and an unguessable topic (plus optional bearer token).',
    sample: '{"type":"ntfy","label":"ntfy Alerts","server_url":"https://ntfy.sh","topic":"hyperade-alerts-xxxx","token":""}',
  },
  webhook: {
    guide: 'Prepare the target JSON webhook URL (optional signing secret; set allow_http to true only for private LAN HTTP endpoints).',
    sample: '{"type":"webhook","label":"Custom Webhook","url":"https://example.com/hook","secret":"","allow_http":false}',
  },
};

export function buildNotifyAgentPrompt(channelType: NotifyChannelType): string {
  const safeType: NotifyChannelType = NOTIFY_TYPES.has(channelType) ? channelType : 'feishu';
  const spec = NOTIFY_PROMPTS[safeType];
  return [
    `Help me configure a HyperADE push notification channel for "${safeType}".`,
    '',
    spec.guide,
    'Walk me through collecting the required values, then reply with ONLY the standard JSON below so I can paste it into HyperADE:',
    '',
    '```json',
    spec.sample,
    '```',
  ].join('\n');
}

export function parseNotifyAgentConfig(
  raw: string,
  fallbackType: NotifyChannelType,
): AgentParseResult<NotifyAgentValues> {
  const obj = parseAgentConfigJson(raw);
  if (!obj) return { ok: false, errorKey: 'arParseInvalidJson' };

  let type: NotifyChannelType = NOTIFY_TYPES.has(fallbackType) ? fallbackType : 'feishu';
  if (Object.hasOwn(obj, 'type') && obj.type !== undefined && obj.type !== null && obj.type !== '') {
    if (typeof obj.type !== 'string') return { ok: false, errorKey: 'arParseInvalidFields' };
    const normalized = obj.type.trim().toLowerCase() as NotifyChannelType;
    if (!NOTIFY_TYPES.has(normalized)) return { ok: false, errorKey: 'arParseInvalidFields' };
    type = normalized;
  }

  const labelField = readOptionalString(obj, ['label', 'alias', 'name']);
  if (!labelField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };

  let allowHttp = false;
  for (const key of ['allow_http', 'allowHttp']) {
    if (!Object.hasOwn(obj, key)) continue;
    const rawBool = obj[key];
    if (rawBool === undefined || rawBool === null) continue;
    if (typeof rawBool !== 'boolean') return { ok: false, errorKey: 'arParseInvalidFields' };
    allowHttp = rawBool;
    break;
  }

  let endpoint = '';
  let secret = '';
  let extra = '';

  if (type === 'feishu' || type === 'dingtalk' || type === 'wecom') {
    const urlField = readOptionalString(obj, ['webhook_url', 'url', 'endpoint']);
    const secretField = readOptionalString(obj, ['secret']);
    if (!urlField.ok || !secretField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
    endpoint = urlField.value;
    secret = type === 'wecom' ? '' : secretField.value;
    if (!endpoint) return { ok: false, errorKey: 'arParseNoFields' };
    if (!isHttpUrl(endpoint)) return { ok: false, errorKey: 'arParseInvalidFields' };
  } else if (type === 'telegram') {
    const baseField = readOptionalString(obj, ['api_base', 'endpoint']);
    const tokenField = readOptionalString(obj, ['bot_token', 'token', 'secret']);
    if (!baseField.ok || !tokenField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
    endpoint = baseField.value;
    secret = tokenField.value;
    if (endpoint && !isHttpUrl(endpoint)) return { ok: false, errorKey: 'arParseInvalidFields' };
    if (Object.hasOwn(obj, 'chat_id') && obj.chat_id !== undefined && obj.chat_id !== null) {
      if (typeof obj.chat_id === 'string') extra = obj.chat_id.trim();
      else if (typeof obj.chat_id === 'number' && Number.isFinite(obj.chat_id)) extra = String(obj.chat_id);
      else return { ok: false, errorKey: 'arParseInvalidFields' };
    } else if (Object.hasOwn(obj, 'extra') && obj.extra !== undefined && obj.extra !== null) {
      if (typeof obj.extra === 'string') extra = obj.extra.trim();
      else return { ok: false, errorKey: 'arParseInvalidFields' };
    }
    if (!secret && !extra) return { ok: false, errorKey: 'arParseNoFields' };
  } else if (type === 'bark') {
    const urlField = readOptionalString(obj, ['server_url', 'url', 'endpoint']);
    const keyField = readOptionalString(obj, ['device_key', 'secret', 'token']);
    if (!urlField.ok || !keyField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
    endpoint = urlField.value || (keyField.value ? 'https://api.day.app' : '');
    secret = keyField.value;
    if (!secret) return { ok: false, errorKey: 'arParseNoFields' };
    if (!isHttpUrl(endpoint)) return { ok: false, errorKey: 'arParseInvalidFields' };
  } else if (type === 'ntfy') {
    const urlField = readOptionalString(obj, ['server_url', 'url', 'endpoint']);
    const topicField = readOptionalString(obj, ['topic', 'extra']);
    const tokenField = readOptionalString(obj, ['token', 'bearer', 'secret']);
    if (!urlField.ok || !topicField.ok || !tokenField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
    endpoint = urlField.value || (topicField.value ? 'https://ntfy.sh' : '');
    extra = topicField.value;
    secret = tokenField.value;
    if (!extra) return { ok: false, errorKey: 'arParseNoFields' };
    if (!isHttpUrl(endpoint)) return { ok: false, errorKey: 'arParseInvalidFields' };
  } else {
    const urlField = readOptionalString(obj, ['url', 'webhook_url', 'endpoint']);
    const secretField = readOptionalString(obj, ['secret']);
    if (!urlField.ok || !secretField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
    endpoint = urlField.value;
    secret = secretField.value;
    if (!endpoint) return { ok: false, errorKey: 'arParseNoFields' };
    if (!isHttpUrl(endpoint)) return { ok: false, errorKey: 'arParseInvalidFields' };
  }

  return {
    ok: true,
    values: {
      type,
      label: labelField.value,
      endpoint,
      secret,
      extra,
      allowHttp,
    },
  };
}

export function buildSshAgentPrompt(opts: {
  host?: string;
  user?: string;
  port?: string | number;
}): string {
  const host = opts.host?.trim();
  const user = opts.user?.trim();
  const port = validPort(opts.port, 1, 65535) ?? 22;
  const target = host ? `${user && !host.includes('@') ? `${user}@` : ''}${host}` : '<user>@<host>';
  return [
    'Help me troubleshoot and configure this SSH remote host for passwordless HyperADE access.',
    '',
    `Target reference: ${target} (port ${port})`,
    '',
    'Checklist & requirements:',
    '1. Verify the local OpenSSH client works with non-interactive key authentication (`ssh -o BatchMode=yes`); HyperADE never reads private keys or passwords.',
    '2. Verify the remote host has Python 3.10 or newer (`python3 --version`).',
    '3. Ensure `~/.ssh/config` for this host has no extra `LocalForward`, `RemoteForward`, or `DynamicForward` rules.',
    '4. Once verified, reply with ONLY the standard JSON below so I can paste it straight into HyperADE:',
    '',
    '```json',
    JSON.stringify({
      host: host || 'dev-box',
      port,
      user: user || '',
      name: host || 'Lab Host',
    }),
    '```',
  ].join('\n');
}

export function parseSshAgentConfig(raw: string): AgentParseResult<SshAgentValues> {
  const obj = parseAgentConfigJson(raw);
  if (!obj) return { ok: false, errorKey: 'arParseInvalidJson' };

  const hostField = readOptionalString(obj, ['host', 'hostname', 'alias']);
  if (!hostField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
  const host = hostField.value;
  if (!host || host.length > 253 || host.startsWith('-') || /\s/.test(host)) {
    return { ok: false, errorKey: 'arParseInvalidFields' };
  }

  const userField = readOptionalString(obj, ['user', 'username']);
  if (!userField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
  const user = userField.value;
  if (user.length > 64 || (user && host.includes('@'))) {
    return { ok: false, errorKey: 'arParseInvalidFields' };
  }

  let port: string | undefined;
  if (Object.hasOwn(obj, 'port') && obj.port !== undefined && obj.port !== null && obj.port !== '') {
    const parsed = validPort(obj.port, 1, 65535);
    if (parsed === null) return { ok: false, errorKey: 'arParseBadPort' };
    port = String(parsed);
  }

  const nameField = readOptionalString(obj, ['name', 'label']);
  if (!nameField.ok) return { ok: false, errorKey: 'arParseInvalidFields' };
  const name = (nameField.value || host).slice(0, 80);

  return {
    ok: true,
    values: {
      host,
      ...(port ? { port } : {}),
      ...(user ? { user } : {}),
      name,
    },
  };
}
