import { t } from './i18n';

import { lazy, Suspense } from 'preact/compat';
import { useLayoutEffect, useRef, useState } from './kit';
import { errorText } from './api';
import { Card } from './Effects';
import { ArrowUpRight, ScanLine } from './IconsExtra';
import { cardId, openCommander } from './topologyData';
import type { TopologyNode } from './topologyData';
import { agentDisplay, probeLabel, spriteFamily } from './types';
import type { CSSProperties } from './kit';
import type { AgentTarget, MeshAdapter } from './types';
import { agentDescription } from './agentDescription';
import { useStore } from './state';

const InlineDescription = lazy(() => import('./views/InlineDescription'));

export function ProbeButton({ target }: { target: AgentTarget }) {
  // Each node/adapter pair owns its result and request lifetime, including in popovers.
  return <AgentProbe key={JSON.stringify([target.node, target.adapter])} target={target}/>;
}

function AgentProbe({ target }: { target: AgentTarget }) {
  const active = useRef<AbortController>();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState('');
  useLayoutEffect(() => () => {
    const task = active.current;
    active.current = undefined;
    task?.abort();
  }, []);
  async function probe() {
    if (active.current) return;
    const task = active.current = new AbortController();
    setBusy(true); setResult('');
    try {
      const health = await (await import('./views/setupApi')).probeAgent(target, task.signal);
      if (active.current === task && !task.signal.aborted)
        setResult(health.probe_status === 'ready' ? t('probe.readyLatency', { ms: health.latency_ms }) :
          health.probe_status === 'error' ? health.message : probeLabel(health.probe_status));
    } catch (error) {
      if (active.current === task && !task.signal.aborted && !(error instanceof DOMException && error.name === 'AbortError'))
        setResult(errorText(error));
    } finally {
      if (active.current === task) {
        active.current = undefined;
        setBusy(false);
      }
    }
  }
  return <><button type="button" class="chip" onClick={() => void probe()} disabled={busy}><ScanLine size={12}/>{busy ? t('probe.checking') : t('probe.run')}</button>
    {result && <small role="status">{result}</small>}</>;
}
export function AgentCard({ node, agent, active, simulated, demo, code }: {
  node: TopologyNode; agent: MeshAdapter; active: boolean; simulated: boolean; demo: boolean; code: string;
}) {
  const target = { node: node.id, adapter: agent.id };
  const descriptions = useStore(state => state.theme.agent_descriptions);
  const [editing, setEditing] = useState(false);
  const offline = node.online === false || agent.online === false;
  const running = active && !offline;
  const state = node.online === false ? t('state.offline') : demo ? (simulated && running ? t('probe.demoRunning') : t('probe.standby'))
    : running && agent.probe_status === 'ready' ? t('probe.working') : probeLabel(agent.probe_status ?? 'unverified');
  const features = [agent.capabilities?.models && t('agent.capModels'), agent.capabilities?.approvals && t('agent.capApprovals'), agent.capabilities?.media && t('agent.capMedia')]
    .filter((feature): feature is string => typeof feature === 'string');
  const sub = agentDescription(descriptions, node.id, agent.id, features, node.name);
  return <Card id={cardId(node, agent)} family={agent.id} title={agentDisplay(agent.id, agent.display_name)} code={code}
    sub={sub} active={running} status={state} onOpen={() => openCommander(target)}
    extra={!demo && <button type="button" class="chip" title={t('agent.editDesc')} aria-label={t('agent.editDesc')} disabled={editing} onClick={() => setEditing(true)}>✎</button>}
    subEditor={!demo && editing ? <Suspense fallback={<p>{sub}</p>}>
      <InlineDescription descKey={node.id + ':' + agent.id} fallback={sub} close={() => setEditing(false)}/>
    </Suspense> : undefined}>
    {running && <div class="agent-brief"><i/><span>{simulated ? t('agent.briefSim') : t('agent.briefActive')}</span></div>}
    <div class="chips">{!demo && <ProbeButton target={target}/>}
      {running && <button type="button" class="chip chip-cmd" onClick={() => openCommander(target)}><ArrowUpRight size={12}/>{t('agent.openCommander')}</button>}</div>
  </Card>;
}

export function MicroAgentCard({ node, agent, demo, active }: { node: TopologyNode; agent: MeshAdapter; demo: boolean; active?: boolean }) {
  const target = { node: node.id, adapter: agent.id };
  const offline = node.online === false || agent.online === false;
  const state = node.online === false ? t('state.offline') : demo ? t('probe.standby')
    : active && agent.probe_status === 'ready' ? t('probe.working') : probeLabel(agent.probe_status ?? 'unverified');
  const name = agentDisplay(agent.id, agent.display_name);
  const [, color] = spriteFamily(agent.id);
  return <article class="micro-card" data-node={cardId(node, agent)} style={{ '--unit': color } as CSSProperties} onClick={e => {
    if ((e.target as Element).closest('button,a')) return;
    openCommander(target);
  }}>
    <div class="micro-copy">
      <strong><i class={'micro-dot' + (offline ? ' off' : '')}/>{name}</strong>
      <small>{state}</small>
    </div>
    {!demo && <div class="micro-ops"><ProbeButton target={target}/></div>}
  </article>;
}
