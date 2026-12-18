import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { apiUrl, moduleUrl, typesUrl } from './load.mjs';

const preactUrl = import.meta.resolve('preact');
const hooksUrl = import.meta.resolve('preact/hooks');
const jsxUrl = import.meta.resolve('preact/jsx-runtime');
const fleetUrl = await moduleUrl('fleetSeats.ts', { './types': typesUrl });
const fleet = await import(fleetUrl);

const mkNode = (id, name, opts = {}) => ({
  id, name, online: true, drop_enabled: true, adapters: [{ id: 'codex', online: true }], ...opts,
});

test('MRU dual-seat machine replaces the older seat in place, honors pins, swaps, and backfills archived nodes', () => {
  const nodes = [
    mkNode('host-a', 'Workstation', { transport: 'loopback' }),
    mkNode('host-b', 'Laptop', { transport: 'tailscale' }),
    mkNode('host-c', 'Studio', { transport: 'lan' }),
    mkNode('colab-1', 'Colab A100', { kind: 'ephemeral', transport: 'reverse_tunnel', adapters: [], capabilities: { compute: true, agents: false, drop: true, telemetry: true } }),
  ];
  let s = fleet.reconcileFleetSeats(nodes, 'host-a', { seats: ['', ''], mru: [], pinned: {} });
  assert.deepEqual(s.seats, ['host-a', 'host-b']);

  // Focus left seat -> host-a becomes most recent, host-b is older -> picking host-c replaces right seat in place.
  s = fleet.pickFleetSeat(s, 'host-a', nodes);
  s = fleet.pickFleetSeat(s, 'host-c', nodes);
  assert.deepEqual(s.seats, ['host-a', 'host-c']);

  // Focus right seat (host-c) -> host-a is older -> picking colab-1 replaces left seat in place without jumping host-c.
  s = fleet.pickFleetSeat(s, 'host-c', nodes);
  s = fleet.pickFleetSeat(s, 'colab-1', nodes);
  assert.deepEqual(s.seats, ['colab-1', 'host-c']);

  // Pin left seat -> picking host-b must replace right seat even if right was touched more recently.
  s = fleet.togglePinSeatState(s, 'left');
  s = fleet.pickFleetSeat(s, 'host-c', nodes);
  s = fleet.pickFleetSeat(s, 'host-b', nodes);
  assert.deepEqual(s.seats, ['colab-1', 'host-b']);

  // Swap seats swaps both IDs and pin flags.
  s = fleet.swapFleetSeatsState(s);
  assert.deepEqual(s.seats, ['host-b', 'colab-1']);
  assert.deepEqual(s.pinned, { left: false, right: true });

  // Archive colab-1 -> backfill automatically with an online node, never empty.
  const withoutColab = nodes.filter(n => n.id !== 'colab-1');
  const next = fleet.reconcileFleetSeats(withoutColab, 'host-a', s);
  assert.equal(next.seats[0], 'host-b');
  assert.ok(next.seats[1] && next.seats[1] !== 'host-b');
  assert.equal(next.pinned.right, false);
});

test('4-tier agent density, transport tags, and TTL formatter match v0.4 contract', () => {
  const colab = mkNode('c1', 'Colab', {
    kind: 'ephemeral', transport: 'reverse_tunnel', adapters: [],
    capabilities: { compute: true, agents: false, drop: true, telemetry: true },
    compute: { gpu_name: 'NVIDIA A100', vram_used_mb: 55500, vram_total_mb: 81920 },
  });
  const minimal = mkNode('m1', 'Mini', { transport: 'lan', adapters: [{ id: 'claude-code' }] });
  const standard = mkNode('s1', 'Std', { transport: 'tailscale', adapters: [{ id: 'codex' }, { id: 'agy-acp' }, { id: 'claude-code' }] });
  const heavy = mkNode('h1', 'Heavy', {
    transport: 'loopback',
    adapters: ['codex', 'agy-acp', 'claude-code', 'dsh', 'opencode'].map(id => ({ id })),
  });
  assert.equal(fleet.agentDensityMode(colab), 'compute-only');
  assert.equal(fleet.agentDensityMode(minimal), 'minimal');
  assert.equal(fleet.agentDensityMode(standard), 'standard');
  assert.equal(fleet.agentDensityMode(heavy), 'heavy');
  assert.equal(fleet.transportBadge(colab, false), 'COLAB');
  assert.equal(fleet.transportBadge(minimal, false), 'LAN');
  assert.equal(fleet.transportBadge(standard, false), 'TS');
  assert.equal(fleet.transportBadge({ transport: 'ssh' }, false), 'SSH');
  assert.equal(fleet.transportBadge(heavy, true), 'LOCAL');
  const base = Date.parse('2026-12-16T06:00:00Z');
  assert.equal(fleet.formatTtl('2026-12-16T09:12:00Z', base), '剩余 3h12m');
  assert.equal(fleet.formatTtl('2026-12-16T06:14:30Z', base), '剩余 14m');
  assert.equal(fleet.formatTtl('2026-12-16T05:59:00Z', base), '已到期');
});

test('Extension API v1.1 filters commander_hero_widget and fleet_compute_card by node_kind and adapter_scope', async () => {
  const useStore = 'data:text/javascript,export const getState = () => ({});';
  const ext = await import(await moduleUrl('extensions.tsx', {
    './api': apiUrl, './state': useStore, preact: preactUrl, 'preact/hooks': hooksUrl, 'preact/jsx-runtime': jsxUrl,
  }));
  const extensions = [{
    id: 'ops-kit', status: 'active',
    ui: {
      entry: '/api/ext-assets/ops-kit/ui/index.js',
      slots: [
        { kind: 'commander_hero_widget', id: 'quota', adapter_scope: ['agy-acp', 'codex'], node_kind: 'host' },
        { kind: 'fleet_compute_card', id: 'cloud-gpu', node_kind: 'ephemeral' },
        { kind: 'topology_node_card', id: 'legacy-card', position: 'before_agents' },
      ],
    },
  }];
  assert.equal(ext.extensionSlots(extensions, { kind: 'commander_hero_widget', nodeKind: 'host', adapterId: 'agy-acp' }).length, 1);
  assert.equal(ext.extensionSlots(extensions, { kind: 'commander_hero_widget', nodeKind: 'host', adapterId: 'claude-code' }).length, 0);
  assert.equal(ext.extensionSlots(extensions, { kind: 'commander_hero_widget', nodeKind: 'ephemeral', adapterId: 'codex' }).length, 0);
  assert.equal(ext.extensionSlots(extensions, { kind: 'fleet_compute_card', nodeKind: 'ephemeral' }).length, 1);
  assert.equal(ext.extensionSlots(extensions, { kind: 'fleet_compute_card', nodeKind: 'host' }).length, 0);
  // v1 slots without node_kind/adapter_scope remain universally compatible.
  assert.equal(ext.extensionSlots(extensions, { kind: 'topology_node_card', local: true, nodeKind: 'host', position: 'before_agents' }).length, 1);
});

test('meshGraph upgrades to 360-degree polar fleet for N>=3 with ephemeral dashed links and compute arcs', async () => {
  const stateStub = 'data:text/javascript,export const nodeIsOnline = n => n.online === true; export const nodeAvailability = n => n.online ? "在线" : "离线"; export const threadKey = (t, id) => JSON.stringify([t.node, t.adapter, id]);';
  const hudStub = 'data:text/javascript,export const nodeRtt = ms => ms == null ? "—" : ms + " ms";';
  const topoUrl = await moduleUrl('topologyData.ts', { './state': stateStub + ' export const getState = () => ({}); export const getListRevision = () => 0; export const observedRunning = () => false; export const selectCommander = () => {}; export const useStore = fn => fn({});', './fleetSeats': fleetUrl, './hud': hudStub });
  const { meshGraph } = await import(await moduleUrl('meshGraph.ts', {
    './fleetSeats': fleetUrl, './state': stateStub, './types': typesUrl, './topologyData': topoUrl,
  }));
  const local = mkNode('local', 'Workstation', { transport: 'loopback', adapters: [{ id: 'codex', online: true }] });
  const lan = mkNode('lan-1', 'Notebook', { transport: 'lan', adapters: [{ id: 'claude-code', online: true }] });
  const colab = mkNode('colab-1', 'Colab A100', {
    kind: 'ephemeral', transport: 'reverse_tunnel', adapters: [],
    compute: { gpu_name: 'NVIDIA A100', model_id: 'vllm/model', bound_consumers: ['lan-1'] },
  });
  const data = {
    nodes: [local, lan, colab], local, remotes: [lan, colab], online: 3, demo: false, ready: true,
    extensions: [], icons: {}, observedCount: 0, tsLink: 'COLAB REVERSE',
    running: () => false, simulated: () => false, meshOnline: true,
    singleNode: false, fleetMode: true, fleetSeats: { seats: ['local', 'colab-1'], mru: [], pinned: {} },
    seatLeft: local, seatRight: colab, pairHasEphemeral: true,
  };
  const g = meshGraph(data, false);
  assert.equal(g.polar, true);
  assert.ok(g.nodes.some(n => n.id === 'host/colab-1' && n.ephemeral));
  assert.ok(g.nodes.some(n => n.id === 'compute/colab-1'));
  assert.ok(g.edges.some(e => e.a === 'host/colab-1' && e.b === 'ts' && e.dashed));
  assert.ok(g.edges.some(e => e.a === 'host/lan-1' && e.b === 'host/colab-1' && e.arc));
});

test('all new Wave 4B/4C stylesheets enforce zero Left Accent Borders and Wave 4C modals wire expected routes', async () => {
  for (const file of ['board.css', 'mobileFleet.css', 'cloud.css', 'ops.css', 'controls.css', 'views/colab.css']) {
    const css = await readFile(new URL('../src/' + file, import.meta.url), 'utf8');
    assert.doesNotMatch(css, /\bborder-(?:left|inline-start)\b/i, file);
  }
  const notify = await readFile(new URL('../src/views/NotifyPanel.tsx', import.meta.url), 'utf8');
  assert.match(notify, /'ephemeral\.expiring'/);
  const colab = await readFile(new URL('../src/views/ColabModal.tsx', import.meta.url), 'utf8');
  assert.match(colab, /\/api\/mesh\/ephemeral-invite/);
  assert.match(colab, /archived_ephemeral/);
  const compute = await readFile(new URL('../src/views/ComputeModal.tsx', import.meta.url), 'utf8');
  assert.match(compute, /\/api\/compute\/\$\{encodeURIComponent\(nodeId\)\}\/snippet/);
  assert.match(compute, /\/api\/compute\/\$\{encodeURIComponent\(nodeId\)\}\/bind/);
});
