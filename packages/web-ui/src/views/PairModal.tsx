import { t } from '../i18n';
import { useId } from 'preact/hooks';
import { useEffect, useLayoutEffect, useRef, useState } from '../kit';
import { ApiError, errorText } from '../api';
import { discoverMesh, pairPeer, unpairPeer } from '../routeApi';
import { RefreshButton } from '../RefreshButton';
import { RefreshCw } from '../openIcons';
import { beginWrite, getState, refreshMeshAfterWrite, subscribePeerPaired, useStore, type PairedPeer } from '../state';
import type { DiscoveredPeer, Discovery, HandshakeStatus, MeshNode, PairResponse } from '../types';
import { Modal, NodeIcon, Notice } from '../ui';
import { changeHostNode, readHostNode, readLanSecurity, setupError, writeLanSecurity } from './setupApi';
import type { HostNode, LanSecurityPolicy } from './setupApi';
import './pair.css';

function discoveredPeer(peer: DiscoveredPeer) {
  const current = 'hostname' in peer;
  const ip = peer.tailscale_ip;
  const port = peer.port ?? 18090;
  return {
    key: `${ip}/${port}`, id: current ? peer.node_id : peer.id,
    name: (current ? peer.hostname : peer.name) || ip, ip, port,
    online: current ? peer.online : undefined, paired: current && peer.paired,
  };
}

type PairTarget = ReturnType<typeof discoveredPeer>;

// A discovery name is a hint, never a pairing identity or a routing key.
function networkLabel(peer: MeshNode, discovery?: Discovery) {
  const matches = discovery?.peers.map(discoveredPeer).filter(row =>
    row.paired && row.id === peer.id && row.ip === peer.tailscale_ip && row.port === peer.port);
  if (matches?.length !== 1) return '';
  const { name, ip } = matches[0];
  return name !== peer.name && name !== ip ? name : '';
}

// This only selects guidance. The Hub still authorizes the exact LAN CIDR.
function isLanPeer(ip: string) {
  if (/^\d{1,3}(?:\.\d{1,3}){3}$/.test(ip)) {
    const octets = ip.split('.').map(Number);
    const [a, b] = octets;
    return octets.every(n => n <= 255) && a !== 127 && !(a === 100 && b >= 64 && b <= 127);
  }
  if (!ip.includes(':') || !/^[\da-f:.]+$/i.test(ip)) return false;
  try {
    const host = new URL('http://[' + ip + ']/').hostname;
    return host !== '[::1]' && !host.startsWith('[fd7a:115c:a1e0:');
  } catch { return false; }
}

function pairError(error: unknown) {
  const code = error instanceof ApiError ? error.code : error instanceof Error ? error.message : error;
  switch (code) {
    case 'optional_crypto_required': return t('pairCryptoRequired');
    case 'encryption_required': return t('pairEncryptionRequired');
    case 'node_already_paired': return t('pairAlreadySaved');
    case 'tailscale_unavailable': return t('noTailscale');
    default: return setupError(error);
  }
}

function normalizedIp(ip: string) {
  if (!ip.includes(':')) return ip.trim();
  const host = ip.trim().toLowerCase().replace(/^\[(.+)\]$/, '$1');
  if (!/^[\da-f:.]+$/.test(host)) return '';
  try { return new URL('http://[' + host + ']/').hostname.slice(1, -1); }
  catch { return ''; }
}

function matchesTarget(peer: PairTarget, result: PairResponse, node: MeshNode, registered?: MeshNode) {
  const id = result.peer?.id || peer.id;
  if (!id?.trim() || node.id !== id || (peer.id && peer.id !== id)) return false;
  const ip = normalizedIp(peer.ip);
  // The receipt can identify the peer, but only the fresh snapshot can confirm its endpoint.
  const hasEndpoint = [node, registered].some(row => row?.id === id && row.tailscale_ip && row.port != null);
  return !!ip && hasEndpoint && [result.peer, node, registered].every(row =>
    (row?.tailscale_ip == null || normalizedIp(row.tailscale_ip) === ip) &&
    (row?.port == null || row.port === peer.port));
}

function handshakeStage(result: PairResponse, node?: MeshNode, retry = false): HandshakeStatus {
  // A receipt alone never proves that the newly saved peer is reachable.
  const initial = result.handshake_error ? 'failed' : result.handshake_status;
  if (!node) return initial === 'failed' ? 'failed' : 'saved';
  if (!retry && initial === 'failed') return 'failed';
  if (node.handshake_error) return 'failed';
  if (node.handshake_status === 'connected' && node.online === false) return 'saved';
  if (node.handshake_status) return node.handshake_status;
  if (!retry && initial && initial !== 'connected') return initial;
  if (node.online === true) return 'connected';
  return initial && initial !== 'connected' ? initial : 'saved';
}

function PairDialog({ peer, close, success, localSetup, discovery }: {
  peer: PairTarget; close: () => void; success: (receipt: PairResponse) => void; localSetup: boolean;
  discovery?: Discovery;
}) {
  const epoch = useStore(state => state.epoch);
  const mesh = useStore(state => state.mesh);
  const [code, setCode] = useState('');
  const [mutual, setMutual] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState<PairResponse>();
  const [stage, setStage] = useState<HandshakeStatus>('saved');
  const checking = useRef<AbortController>();
  useLayoutEffect(() => () => checking.current?.abort(), [epoch]);
  const lan = receipt?.transport === 'lan' || isLanPeer(peer.ip);
  const blocked = lan && (discovery?.crypto_available === false || mesh?.crypto_available === false);

  const active = (controller: AbortController) => checking.current === controller &&
    !controller.signal.aborted && getState().epoch === epoch;

  async function checkConnection(result: PairResponse, retry = false) {
    const controller = checking.current;
    if (!controller || !active(controller)) return;
    setBusy(true);
    setError(!retry && result.handshake_error ? pairError(result.handshake_error) : '');
    setStage(!retry && (result.handshake_error || result.handshake_status === 'failed') ? 'failed' : 'handshaking');
    try {
      const snapshot = await refreshMeshAfterWrite(controller.signal);
      if (!active(controller)) return;
      const node = (snapshot?.nodes ?? snapshot?.peers)?.find(row => row.id !== snapshot?.self?.id &&
        matchesTarget(peer, result, row, snapshot?.peers?.find(entry => entry.id === row.id)));
      if ((result.transport === 'lan' || lan) && (snapshot?.crypto_available === false ||
          node?.crypto_available === false || (!retry && result.crypto_available === false))) {
        setStage('failed');
        setError(t('pairCryptoRequired'));
        return;
      }
      const next = handshakeStage(result, node, retry);
      setStage(next);
      if (next === 'connected') success(result);
      else if (next === 'failed') {
        const reason = node?.handshake_error || result.handshake_error;
        if (reason) setError(pairError(reason));
      } else if (!snapshot) setError(getState().meshError);
    } catch (err) {
      if (active(controller)) { setStage('saved'); setError(pairError(err)); }
    } finally { if (active(controller)) setBusy(false); }
  }

  async function submit() {
    if (!/^[0-9]{6}$/.test(code) || busy || blocked || receipt) return;
    // Both Enter and a click can reach the same render before busy is committed.
    if (checking.current && !checking.current.signal.aborted) return;
    const controller = checking.current = new AbortController();
    setBusy(true);
    setError('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await pairPeer({ code, tailscale_ip: peer.ip, port: peer.port, mutual: localSetup && mutual });
      if (!active(controller)) return;
      if (result?.paired !== true) throw new Error(result?.error || t('pairFailed'));
      setCode('');
      setReceipt(result);
      void checkConnection(result);
    } catch (err) {
      if (active(controller)) {
        checking.current = undefined;
        setError(pairError(err));
        setBusy(false);
      }
    }
    finally { end?.(); }
  }
  if (receipt) return <Modal title={t('pairNode')} close={close}>
    <div class="stack">
      <strong role="status">{peer.name} · {t('pairSaved')}
        {stage === 'handshaking' && ' · ' + t('pairHandshaking')}
        {stage === 'failed' && ' · ' + t('pairHandshakeFailed')}
        {stage === 'connected' && ' · ' + t('pairConnected')}
      </strong>
      {error && <Notice error>{error}</Notice>}
      {stage !== 'connected' && <p>{lan ? t('pairLanChecklist') : t('pairPending')}</p>}
      <div class="row wrap">
        <button type="button" onClick={close}>{t('close')}</button>
        <button type="button" disabled={busy} class="primary" onClick={() => void checkConnection(receipt, true)}>{t('refresh')}</button>
      </div>
    </div>
  </Modal>;
  return <Modal title={t('pairNode')} close={close} busy={busy}>
    <form class="stack" onSubmit={event => { event.preventDefault(); void submit(); }}>
      <p>{t('checkPeer')} <strong>{peer.name}</strong>{t('peerCode')}</p>
      <label class="field"><span>{t('nodeIp')}</span><input type="text" value={peer.ip} readOnly/></label>
      <label class="field"><span>{t('port')}</span><input type="text" value={peer.port} readOnly/></label>
      {lan && <Notice error={blocked}>{blocked ? t('pairCryptoRequired') : t('pairLanRequirement')}</Notice>}
      <label class="field"><span>{t('pairCode')}</span>
        <input class="pair-code" type="text" value={code} inputMode="numeric" autoComplete="one-time-code" autoFocus
          pattern="[0-9]{6}" maxLength={6} required disabled={busy}
          onInput={event => { const input = event.currentTarget; input.value = input.value.replace(/\D/g, ''); setCode(input.value); }}/>
      </label>
      {localSetup && <label class="row"><input type="checkbox" checked={mutual} disabled={busy}
        onChange={event => setMutual(event.currentTarget.checked)}/>{t('mutual')}</label>}
      {error && <Notice error>{error}</Notice>}
      <button type="submit" class="primary" disabled={busy || blocked || code.length !== 6}>
        {busy ? t('pairing') : t(localSetup && mutual ? 'confirmMutualPair' : 'confirmPair')}
      </button>
    </form>
  </Modal>;
}

function hostFailure(error: unknown, port: number, fallback?: string) {
  switch (error instanceof ApiError ? error.code : error) {
    case 'host_port_in_use': return t('hostPortInUse', { port });
    case 'host_address_unavailable': return t('hostAddressUnavailable');
    case 'host_port_restricted': return t('hostPortRestricted', { port });
    case 'host_node_bind_failed': return t('hostBindFailed', { port });
    case 'host_node_already_running': return t('hostAlreadyRunning');
    case 'host_node_not_running': return t('hostNotRunning');
    case 'tailscale_unavailable': return t('noTailscale');
    default: return pairError(fallback || error);
  }
}

function HostNodePanel({ setWorking, close }: { setWorking: (value: boolean) => void; close: () => void }) {
  const [host, setHost] = useState<HostNode>();
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [deadline, setDeadline] = useState(0);
  const [now, setNow] = useState(0);
  const attempt = useRef<string>();
  const mutation = useRef(0);
  const updating = useRef(false);
  const [paired, setPaired] = useState<PairedPeer>();
  const closeRef = useRef(close);
  closeRef.current = close;

  useEffect(() => {
    if (paired) return;
    return subscribePeerPaired(peer => {
      if (!updating.current && peer.challenge_id === attempt.current) setPaired(current => current ?? peer);
    });
  }, [paired]);

  useEffect(() => {
    if (paired) return;
    let disposed = false, timer: number, pending: AbortController | undefined;
    const read = async () => {
      const version = mutation.current;
      const valid = () => !disposed && version === mutation.current;
      if (!updating.current) {
        const controller = pending = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 8000);
        try {
          const next = await readHostNode(controller.signal);
          if (controller.signal.aborted || typeof next?.running !== 'boolean' ||
              typeof next.tailscale_available !== 'boolean' || !Number.isInteger(next.port)) throw new Error();
          if (valid()) show(next);
        } catch {
          // Keep the attempt/deadline for a matching receipt, never display a stale code or running state.
          if (valid()) { setHost(undefined); setError(t('hostReadFailed')); }
        } finally {
          window.clearTimeout(timeout);
          pending = undefined;
          if (valid()) setBusy(false);
        }
      }
      if (!disposed) timer = window.setTimeout(() => void read(), 2000);
    };
    void read();
    return () => { disposed = true; pending?.abort(); window.clearTimeout(timer); };
  }, [paired, refresh]);

  useEffect(() => {
    if (!paired) return;
    const timer = window.setTimeout(() => {
      void refreshMeshAfterWrite();
      closeRef.current();
    }, 1500);
    return () => window.clearTimeout(timer);
  }, [paired]);

  function show(next: HostNode) {
    const time = Date.now();
    const id = next.active_code?.challenge_id ?? next.pending_challenge_id;
    const receipt = next.pair_receipt;
    if (receipt?.challenge_id && receipt.challenge_id === attempt.current) setPaired(current => current ?? receipt);
    const unchanged = id === attempt.current;
    attempt.current = id;
    setHost(next); setNow(time); setError('');
    const expires = time + 1000 * (next.active_code?.expires_in ?? 0);
    setDeadline(previous => unchanged && previous ? Math.min(previous, expires) : expires);
  }

  const seconds = Math.max(0, Math.ceil((deadline - now) / 1000));
  useEffect(() => {
    if (!deadline || paired) return;
    const timer = window.setInterval(() => {
      const time = Date.now();
      setNow(time);
      if (time >= deadline) window.clearInterval(timer);
    }, 250);
    return () => window.clearInterval(timer);
  }, [deadline, paired]);

  // A manual read replaces the old poll. Never renew a challenge or extend its deadline.
  function refreshStatus() {
    if (busy || updating.current) return;
    mutation.current++;
    setBusy(true); setRefresh(n => n + 1);
  }

  async function update(action: 'enable' | 'code' | 'disable') {
    if (busy || updating.current || !host) return;
    if (action === 'enable' && (!host.tailscale_available || host.running)) return;
    if (action === 'disable' && !window.confirm(t('hostStopConfirm'))) return;
    if (action === 'code' && (seconds || host.pending_challenge_id) && !window.confirm(t('hostNewCodeConfirm'))) return;
    updating.current = true;
    mutation.current++;
    attempt.current = undefined;
    setBusy(true); setWorking(true); setError('');
    try { show(await changeHostNode(action)); }
    catch (err) { setHost(undefined); setError(hostFailure(err, host.port)); }
    finally { updating.current = false; setBusy(false); setWorking(false); }
  }

  if (paired) return <div class="panel stack" role="status">
    <strong>{t('pairedWith', { name: paired.name })}</strong>
    <p class="muted">{t('refreshPair')}</p>
  </div>;

  const offline = host && !host.running && !host.tailscale_available;
  const lastFailure = host?.error && host.error_code !== 'tailscale_unavailable'
    ? hostFailure(host.error_code, host.error_port ?? host.port, host.error) : '';
  const message = error || (offline ? t('noTailscale') : lastFailure && t('hostLastFailure', { reason: lastFailure }));
  return <div class="stack peer-row">
    <p>{t('pairingHint')}</p>
    <div class="row spread wrap">
      <span role="status">{busy && !updating.current ? t('hostReading')
        : host && t(host.running ? 'hostRunning' : 'hostStopped', { port: host.port })}</span>
      <RefreshButton disabled={busy} onClick={refreshStatus} title={t('hostReadHint')}>
        <RefreshCw size={14}/>{t('hostRefresh')}
      </RefreshButton>
    </div>
    {message && <Notice error>{message}</Notice>}
    {host?.running && <>
      <p><strong>{host.name}</strong> · <code>{host.tailscale_ip}:{host.port}</code></p>
      <div class="panel stack host-code" data-expired={!seconds || !host.active_code}>
        {seconds > 0 && host.active_code ? <>
          <strong class="pair-code">{host.active_code.code}</strong>
          <small>{t('remaining', { seconds })}</small>
        </> : host.pending_challenge_id ? <span role="status">{t('codeUsed')}</span>
          : <button type="button" class="primary" disabled={busy} onClick={() => void update('code')}>{t('codeExpired')}</button>}
      </div>
      {host.fingerprint && <div><small>{t('fingerprint')}</small><br/>
        <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>{host.fingerprint}</code></div>}
    </>}
    <div class="row wrap">
      {host?.running ? (seconds > 0 || host.pending_challenge_id) &&
        <button type="button" disabled={busy} onClick={() => void update('code')}>{t('refreshCode')}</button>
        : <button type="button" class="primary" disabled={busy || !host?.tailscale_available}
            onClick={() => void update('enable')}>{t('allowPair')}</button>}
      {host && (host.running || host.enabled) &&
        <button type="button" disabled={busy} onClick={() => void update('disable')}>{t('disablePair')}</button>}
    </div>
  </div>;
}

function lanSecurityError(error: unknown) {
  switch (error instanceof ApiError && error.code) {
    case 'invalid_setup': return t('lanInvalid');
    case 'local_setup_only': return t('lanLocalOnly');
    case 'registry_too_large': return t('lanRegistryFull');
    default: return setupError(error);
  }
}

function LanSecurityPanel() {
  const epoch = useStore(state => state.epoch);
  const [policy, setPolicy] = useState<LanSecurityPolicy>();
  const [required, setRequired] = useState(false);
  const [cidrs, setCidrs] = useState('');
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState('');
  const request = useRef<AbortController>();
  const encryptionChanged = policy && required !== policy.require_encryption;
  const cidrsChanged = policy && cidrs !== policy.lan_pair_cidrs.join('\n');
  const dirty = encryptionChanged || cidrsChanged;

  function clearFeedback() { setSaved(false); setError(''); }

  async function sync(save = false) {
    const state = getState();
    if (request.current || state.epoch !== epoch || state.demo || state.switching || state.mesh?.local_setup !== true) return;
    if (save && !dirty) return;
    const { signal } = request.current = new AbortController();
    setBusy(true); clearFeedback();
    let end: (() => void) | undefined;
    try {
      let next: LanSecurityPolicy;
      if (save) {
        end = beginWrite(epoch);
        // Editing the allowlist alone must not overwrite a newer encryption setting.
        next = await writeLanSecurity({
          require_encryption: encryptionChanged ? required : undefined,
          lan_pair_cidrs: cidrsChanged ? cidrs.split(/[,\r\n\uFF0C]/).map(value => value.trim()).filter(Boolean) : undefined,
        });
      } else next = await readLanSecurity(signal);
      if (signal.aborted || getState().epoch !== epoch) return;
      setCidrs(next.lan_pair_cidrs.join('\n'));
      setRequired(next.require_encryption);
      setPolicy(next);
      if (save) { setSaved(true); void refreshMeshAfterWrite(); }
    } catch (err) { if (!signal.aborted) setError(lanSecurityError(err)); }
    finally {
      end?.();
      request.current = undefined;
      if (!signal.aborted) setBusy(false);
    }
  }

  useEffect(() => {
    void sync();
    return () => request.current?.abort();
  }, []);

  return <details class="peer-row">
    <summary>{t('lanTitle')}{policy && <small> · {t(policy.crypto_available ? 'lanCryptoReady' : 'lanCryptoMissing')}</small>}</summary>
    <div class="stack">
      {policy && <>
        <label class="row">
          <input type="checkbox" role="switch" disabled={busy} checked={required}
            onChange={e => { clearFeedback(); setRequired(e.currentTarget.checked); }}/>
          {t('lanRequire')}
        </label>
        {required && !policy.crypto_available && <p role="alert">{t('lanWarning')}</p>}
        <label class="field"><span>{t('lanCidrs')}</span>
          <textarea rows={3} spellcheck={false} disabled={busy} value={cidrs} placeholder="192.168.1.0/24"
            onInput={e => { clearFeedback(); setCidrs(e.currentTarget.value); }}/>
          <small>{t('lanCidrsHint')}</small>
        </label>
      </>}
      {error && <Notice error>{error}</Notice>}
      <div class="row wrap">
        <button type="button" class="primary" disabled={busy || (!!policy && !dirty)}
          aria-busy={busy} onClick={() => void sync(!!policy)}>
          {t(busy ? 'processing' : policy ? 'save' : 'refresh')}
        </button>
        {saved && <small role="status">{t('lanSaved')}</small>}
      </div>
    </div>
  </details>;
}

export default function PairModal({ close, onNotice, onOpenColab }: {
  close: () => void;
  onNotice: (msg: string) => void;
  onOpenColab?: () => void;
}) {
  const nodes = useStore(state => state.nodes);
  const self = useStore(state => state.mesh?.self?.id);
  const peers = useStore(state => state.mesh?.peers);
  const demo = useStore(state => state.demo);
  const epoch = useStore(state => state.epoch);
  const ready = useStore(state => Boolean(state.mesh));
  const localSetup = useStore(state => state.mesh?.local_setup === true) && !demo;
  const tabId = useId();
  const [discovery, setDiscovery] = useState<Discovery>();
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState('');
  const [paired, setPaired] = useState('');
  const [target, setTarget] = useState<PairTarget>();
  const [revoke, setRevoke] = useState<{ id: string; name: string }>();
  const [revoking, setRevoking] = useState(false);
  const [revokeError, setRevokeError] = useState('');
  const [hostTab, setHostTab] = useState(false);
  const [hostWorking, setHostWorking] = useState(false);
  const [lanIp, setLanIp] = useState('');
  const [lanPort, setLanPort] = useState('18090');

  useEffect(() => {
    if (!ready || demo || hostTab) return;
    const abort = new AbortController();
    setError(''); setScanning(true);
    void discoverMesh(abort.signal).then(result => { if (!abort.signal.aborted) setDiscovery(result); })
      .catch(err => { if (!abort.signal.aborted) setError(pairError(err)); })
      .finally(() => { if (!abort.signal.aborted) setScanning(false); });
    return () => abort.abort();
  }, [scan, ready, demo, hostTab]);

  async function unpair() {
    if (revoking || !revoke || getState().demo || getState().mesh?.self?.id === revoke.id ||
        !getState().mesh?.peers?.some(peer => peer.id === revoke.id)) return;
    setRevoking(true); setRevokeError(''); onNotice('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await unpairPeer(revoke.id);
      if (result?.unpaired !== true || result.node_id !== revoke.id || typeof result.remote_revoked !== 'boolean') {
        throw new Error(t('unpairError'));
      }
      onNotice(result.remote_revoked ? t('revoked', { name: revoke.name })
        : t('localOnly', { name: revoke.name }));
      setRevoke(undefined); setPaired('');
      await refreshMeshAfterWrite();
      setScan(v => v + 1);
    } catch (err) { setRevokeError(errorText(err)); }
    finally { end?.(); setRevoking(false); }
  }

  const nearby = discovery?.peers.map(discoveredPeer).filter(peer =>
    !peer.paired && peer.key !== paired && peer.ip !== discovery.self?.tailscale_ip && !(peer.id && peer.id === self) &&
    !nodes.some(node => node.id === peer.id || node.tailscale_ip === peer.ip));

  if (target) {
    return <PairDialog key={target.key} peer={target} discovery={discovery} localSetup={localSetup && !isLanPeer(target.ip)} close={() => setTarget(undefined)} success={receipt => {
      setPaired(target.key); setTarget(undefined); close();
      onNotice(t('pairConnected') + ' · ' + (receipt.host_confirmed === false ? t('pendingPeer')
        : receipt.mutual ? t('mutualDone') : t('oneWayDone')));
    }}/>;
  }
  if (revoke) {
    return <Modal title={t('unpair')} close={() => setRevoke(undefined)} busy={revoking}>
      <div class="stack">
        <p>{t('revoke')} <strong>{revoke.name}</strong> {t('revokeSuffix')}</p>
        {revokeError && <Notice error>{revokeError}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={revoking} onClick={() => setRevoke(undefined)}>{t('back')}</button>
          <button type="button" disabled={revoking} class="primary" onClick={() => void unpair()}>{revoking ? t('unpairing') : t('confirmUnpair')}</button>
        </div>
      </div>
    </Modal>;
  }

  return <Modal title={t('discoverNodes')} close={close} busy={hostWorking}>
    <div class="stack">
      {localSetup && <div class="pair-tabs" role="tablist" aria-label={t('directionPair')} onKeyDown={event => {
        if (hostWorking || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === 'Home' ? false : event.key === 'End' ? true : !hostTab;
        setHostTab(next);
        document.getElementById(tabId + (next ? '-host' : '-join'))?.focus();
      }}>
        {[false, true].map(host => <button key={String(host)} type="button" role="tab" disabled={hostWorking}
          id={tabId + (host ? '-host' : '-join')} aria-controls={tabId + '-panel'} tabIndex={hostTab === host ? 0 : -1}
          aria-selected={hostTab === host} onClick={() => setHostTab(host)}>
          {host ? t('generatePeer') : t('joinPeer')}
        </button>)}
      </div>}
      <div class="stack" id={tabId + '-panel'} role={localSetup ? 'tabpanel' : undefined}
        aria-labelledby={localSetup ? tabId + (hostTab ? '-host' : '-join') : undefined}>
      {hostTab && localSetup ? <HostNodePanel setWorking={setHostWorking} close={close}/> : <>
      <div class="row spread">
        <span class="eyebrow">{t('patchDiscovery')}</span>
        <RefreshButton disabled={scanning} onClick={() => { setDiscovery(undefined); setScan(v => v + 1); }}>
          <RefreshCw size={14}/>{scanning ? t('scanning') : t('rescanPeers')}
        </RefreshButton>
      </div>
      {error && <Notice error>{error}</Notice>}
      {!scanning && !error && !nearby?.length && <p class="empty">{t('noPeers')}</p>}
      {peers?.filter(peer => peer.id !== self).map(peer => {
        const label = networkLabel(peer, discovery);
        const ip = peer.tailscale_ip;
        return <div class="peer-row row spread wrap" key={peer.id}>
          <div class="row" style={{ minWidth: 0, overflowWrap: 'anywhere' }}><NodeIcon/><div>
            <strong>{peer.name}</strong>{label && <small> · Tailscale: <bdi>{label}</bdi></small>}
            <br/><small>{t('paired')} {ip?.includes(':') ? '[' + ip + ']' : ip}:{peer.port}</small>
          </div></div>
          <button type="button" onClick={() => { setRevokeError(''); setRevoke(peer); }}>{t('unpair')}</button>
        </div>;
      })}
      {nearby?.map(peer => <div class="peer-row row spread wrap" key={peer.key}>
        <div class="row"><NodeIcon/><div><strong>{peer.name}</strong><br/><small>{peer.ip} · {peer.online === false ? t('offline') : t('canConnect')}</small></div></div>
        <button type="button" disabled={peer.online === false} onClick={() => setTarget(peer)}>{t('inputCode')}</button>
      </div>)}
      <form class="peer-row stack" onSubmit={event => {
        event.preventDefault();
        const ip = lanIp.trim();
        const port = Number(lanPort);
        if (!ip || !Number.isInteger(port) || port < 1024 || port > 65535) return;
        setTarget({ key: `${ip}/${port}`, id: null, name: ip, ip, port, online: true, paired: false });
      }}>
        <small>{t('addressHint')}</small>
        <div class="row wrap">
          <input type="text" placeholder={t('peerIp')} value={lanIp} onInput={e => setLanIp(e.currentTarget.value)} style={{ flex: 1, minWidth: '140px' }}/>
          <input type="number" min={1024} max={65535} value={lanPort} onInput={e => setLanPort(e.currentTarget.value)} style={{ width: '90px' }} aria-label={t('port')}/>
          <button type="submit" disabled={!lanIp.trim()}>{t('pairAddress')}</button>
        </div>
      </form>
      {localSetup && onOpenColab && <div class="peer-row row spread wrap">
        <div><strong>{t('cloudGpu')}</strong><br/><small>{t('inviteHint')}</small></div>
        <button type="button" class="primary" onClick={onOpenColab}>{t('generateCode')}</button>
      </div>}
      </>}
      </div>
      {localSetup && !demo && <LanSecurityPanel key={epoch}/>}
    </div>
  </Modal>;
}
