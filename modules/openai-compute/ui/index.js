const SYNC_EVENT = "hm-openai-compute-updated";
let nextProbeSeq = 0;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function mount(slot, container, api) {
  let disposed = false;
  let configured = null;
  let appliedProbeSeq = 0;
  let loadSeq = 0;
  let localProbing = false;
  let activeProbeSeq = 0;
  const kind = typeof slot === "string" ? slot : slot?.kind;
  const compact = kind === "topology_node_card";
  const maxChips = compact ? 6 : 16;

  const root = el("section", compact ? "hm-oai hm-oai-compact" : "hm-oai");
  const head = el("div", "hm-oai-head");
  const title = el("strong", "hm-oai-title", (slot && slot.label) || "OpenAI-Compatible");
  const controls = el("div", "hm-oai-controls");
  const badge = el("span", "hm-oai-badge", "Idle");
  const probeBtn = el("button", "hm-oai-btn", "Probe");
  probeBtn.type = "button";
  controls.append(badge, probeBtn);
  head.append(title, controls);

  const meta = el("div", "hm-oai-meta", "Not probed yet.");
  const chips = el("div", "hm-oai-chips");
  const hint = el("div", "hm-oai-hint");
  hint.hidden = true;
  hint.append(el("span", "", "Set base_url via "));
  const link = el("a", "hm-oai-link", "Settings -> Extensions");
  link.href = "#settings/extensions";
  hint.append(link, el("span", "", " (when available) or "));
  hint.append(el("code", "", "POST /api/extensions/openai-compute/config"));
  hint.append(el("span", "", "."));

  root.append(head, meta, chips, hint);
  container.replaceChildren(root);

  function render(data) {
    if (!data || typeof data !== "object") return;
    if (data.label) title.textContent = data.label;
    configured = Boolean(data.configured);
    hint.hidden = configured;
    probeBtn.disabled = localProbing || configured === false;

    if (!configured) {
      badge.textContent = "Unconfigured";
      badge.dataset.tone = "warn";
      meta.textContent = "Configure an OpenAI-compatible base URL.";
      chips.replaceChildren();
      return;
    }

    if (!data.checked) {
      badge.textContent = "Ready";
      badge.dataset.tone = "muted";
      meta.textContent = `${data.host || "Endpoint"} · click Probe to check /models`;
      chips.replaceChildren();
      return;
    }

    if (data.online) {
      badge.textContent = "Online";
      badge.dataset.tone = "ok";
      const parts = [data.host, `${data.model_count ?? 0} model${data.model_count === 1 ? "" : "s"}`];
      if (typeof data.latency_ms === "number") parts.push(`${data.latency_ms} ms`);
      meta.textContent = parts.filter(Boolean).join(" · ");
    } else {
      badge.textContent = "Offline";
      badge.dataset.tone = "bad";
      const parts = [data.host, data.error || "Probe failed"];
      if (typeof data.latency_ms === "number") parts.push(`${data.latency_ms} ms`);
      meta.textContent = parts.filter(Boolean).join(" · ");
    }

    chips.replaceChildren();
    const models = Array.isArray(data.models) ? data.models : [];
    for (const id of models.slice(0, maxChips)) {
      chips.append(el("span", "hm-oai-chip", String(id)));
    }
    if (models.length > maxChips) {
      chips.append(el("span", "hm-oai-chip hm-oai-more", `+${models.length - maxChips} more`));
    }
    if (typeof api.notifyLayout === "function") api.notifyLayout();
  }

  function applyProbe(seq, data, sync = false) {
    if (disposed || seq <= appliedProbeSeq) return false;
    appliedProbeSeq = seq;
    render(data);
    if (sync) {
      window.dispatchEvent(new CustomEvent(SYNC_EVENT, { detail: { seq, data } }));
    }
    return true;
  }

  async function loadCached() {
    const myLoad = ++loadSeq;
    const snapProbe = nextProbeSeq;
    try {
      const data = await api.fetchExt("models");
      if (disposed || myLoad !== loadSeq || appliedProbeSeq > 0 || nextProbeSeq !== snapProbe) return;
      render(data);
    } catch {
      if (!disposed && myLoad === loadSeq && appliedProbeSeq === 0 && nextProbeSeq === snapProbe) {
        badge.textContent = "Error";
        badge.dataset.tone = "bad";
        meta.textContent = "Could not read cached model status.";
      }
    }
  }

  probeBtn.addEventListener("click", async () => {
    const seq = ++nextProbeSeq;
    const probeSeq = ++activeProbeSeq;
    localProbing = true;
    probeBtn.disabled = true;
    badge.textContent = "Probing...";
    badge.dataset.tone = "muted";
    try {
      const data = await api.fetchExt("probe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      applyProbe(seq, data, true);
    } catch (err) {
      if (disposed || seq <= appliedProbeSeq) return;
      if (err && err.data && typeof err.data === "object") {
        applyProbe(seq, err.data, true);
      } else {
        appliedProbeSeq = seq;
        badge.textContent = "Error";
        badge.dataset.tone = "bad";
        meta.textContent = "Probe failed.";
      }
    } finally {
      if (probeSeq === activeProbeSeq) {
        localProbing = false;
        if (!disposed) probeBtn.disabled = configured === false;
      }
    }
  });

  const onSync = (event) => {
    if (disposed) return;
    const detail = event?.detail;
    if (!detail || typeof detail !== "object") return;
    const seq = detail.seq;
    if (typeof seq !== "number" || !Number.isFinite(seq) || seq <= appliedProbeSeq) return;
    appliedProbeSeq = seq;
    render(detail.data);
  };
  window.addEventListener(SYNC_EVENT, onSync);

  void loadCached();
  return () => {
    disposed = true;
    appliedProbeSeq = Number.POSITIVE_INFINITY;
    activeProbeSeq += 1;
    localProbing = false;
    window.removeEventListener(SYNC_EVENT, onSync);
    container.replaceChildren();
  };
}
