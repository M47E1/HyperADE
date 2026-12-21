import { t, withScope } from './i18n';
import { lazy, useLayoutEffect, useRef, useState } from './kit';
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
import type { probeAgent } from './views/setupApi';

const InlineDescription = lazy(() => withScope('shared', import('./views/InlineDescription')),
  ({ fallback }) => <p>{fallback}</p>);

export function ProbeButton({ target }: { target: AgentTarget }) {
  // Each node/adapter pair owns its result and request lifetime, including in popovers.
  return <AgentProbe key={JSON.stringify([target.node, target.adapter])} target={target}/>;
}

function AgentProbe({ target }: { target: AgentTarget }) {
  const active = useRef<AbortController>();
  const [busy, setBusy] = useState(false);
  type Health = Awaited<ReturnType<typeof probeAgent>>;
  const [result, setResult] = useState<Health | { error: unknown }>();
  useLayoutEffect(() => () => {
    const task = active.current;
    active.current = undefined;
    task?.abort();
  }, []);
  async function probe() {
    if (active.current) return;
    const task = active.current = new AbortController();
    setBusy(true); setResult(undefined);
    try {
      const health = await (await import('./views/setupApi')).probeAgent(target, task.signal);
      if (active.current === task && !task.signal.aborted) setResult(health);
    } catch (error) {
      if (active.current === task && !task.signal.aborted && !(error instanceof DOMException && error.name === 'AbortError'))
        setResult({ error });
    } finally {
      if (active.current === task) {
        active.current = undefined;
        setBusy(false);
      }
    }
  }
  return <><button type="button" class="chip" onClick={() => void probe()} disabled={busy}><ScanLine size={12}/>{busy ? t('probing') : t('probe')}</button>
    {result && <small role="status">{'error' in result ? errorText(result.error)
      : result.probe_status === 'ready' ? t('latency', { ms: result.latency_ms })
      : result.probe_status === 'error' ? result.message : t(probeLabel[result.probe_status])}</small>}</>;
}
export function AgentCard({ node, agent, active, simulated, demo, code, canProbe = true }: {
  node: TopologyNode; agent: MeshAdapter; active: boolean; simulated: boolean; demo: boolean; code: string; canProbe?: boolean;
}) {
  const target = { node: node.id, adapter: agent.id };
  const descriptions = useStore(state => state.theme.agent_descriptions);
  const [editing, setEditing] = useState(false);
  const offline = node.online === false || agent.online === false;
  const running = active && !offline;
  const showProbe = !demo && canProbe && (offline || agent.probe_status !== 'ready');
  const state = node.online === false ? t('offline') : demo ? (simulated && running ? t('simRun') : t('idle'))
    : running && agent.probe_status === 'ready' ? t('working') : t(probeLabel[agent.probe_status ?? 'unverified']);
  const features = [agent.capabilities?.models && t('model'), agent.capabilities?.approvals && t('approval'), agent.capabilities?.media && t('attachments')]
    .filter((feature): feature is string => typeof feature === 'string');
  const sub = agentDescription(descriptions, node.id, agent.id, features, node.name);
  return <Card id={cardId(node, agent)} family={agent.id} title={agentDisplay(agent.id, agent.display_name)} code={code}
    sub={sub} active={running} status={state} onOpen={() => openCommander(target)}
    extra={!demo && <button type="button" class="chip" title={t('editDesc')} aria-label={t('editDesc')} disabled={editing} onClick={() => setEditing(true)}>✎</button>}
    subEditor={!demo && editing
      ? <InlineDescription descKey={node.id + ':' + agent.id} fallback={sub} close={() => setEditing(false)}/>
      : undefined}>
    {running && <div class="agent-brief"><i/><span>{simulated ? t('simBrief') : t('liveBrief')}</span></div>}
    {(showProbe || running) && <div class="chips">{showProbe && <ProbeButton target={target}/>}
      {running && <button type="button" class="chip chip-cmd" onClick={() => openCommander(target)}><ArrowUpRight size={12}/>{t('openCmd')}</button>}</div>}
  </Card>;
}

export function MicroAgentCard({ node, agent, demo, active, canProbe = true }: {
  node: TopologyNode; agent: MeshAdapter; demo: boolean; active?: boolean; canProbe?: boolean;
}) {
  const target = { node: node.id, adapter: agent.id };
  const offline = node.online === false || agent.online === false;
  const showProbe = !demo && canProbe && (offline || agent.probe_status !== 'ready');
  const state = node.online === false ? t('offline') : demo ? t('idle')
    : active && agent.probe_status === 'ready' ? t('working') : t(probeLabel[agent.probe_status ?? 'unverified']);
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
    {showProbe && <div class="micro-ops"><ProbeButton target={target}/></div>}
  </article>;
}
