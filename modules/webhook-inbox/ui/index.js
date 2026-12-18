function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function mountPill(container, api) {
  let disposed = false;
  let reqSeq = 0;
  const pill = el("span", "hm-hook-header-pill");
  const label = el("span", "", "Hooks");
  const count = el("b", "hm-hook-header-count", "0");
  pill.append(label, count);
  container.replaceChildren(pill);

  async function refresh() {
    const seq = ++reqSeq;
    try {
      const data = await api.fetchExt("badge");
      if (disposed || seq !== reqSeq) return;
      const n = Number(data?.unread ?? data?.count ?? 0);
      const safe = Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
      count.textContent = String(safe);
      pill.dataset.active = safe > 0 ? "1" : "0";
    } catch {
      if (!disposed && seq === reqSeq) pill.dataset.active = "0";
    }
  }

  const onRefresh = () => void refresh();
  window.addEventListener("hyperade-badge-refresh", onRefresh);
  void refresh();
  return () => {
    disposed = true;
    reqSeq += 1;
    window.removeEventListener("hyperade-badge-refresh", onRefresh);
    container.replaceChildren();
  };
}

export function mount(slot, container, api) {
  const kind = typeof slot === "string" ? slot : slot?.kind;
  if (kind === "topology_header_widget") {
    return mountPill(container, api);
  }

  let disposed = false;
  let loadSeq = 0;
  let renderSeq = 0;
  let mutEpoch = 0;
  let latestMutId = 0;
  let pendingMuts = 0;
  let mutChain = Promise.resolve();
  let currentUnread = 0;
  let currentEventCount = 0;
  let batchSucceeded = false;
  const pendingBtns = new Set();
  const root = el("section", "hm-hook");
  const head = el("header", "hm-hook-head");
  const titleWrap = el("div", "hm-hook-title");
  const unreadPill = el("span", "hm-hook-pill", "0 unread");
  titleWrap.append(el("h2", "", "Webhook Inbox"), unreadPill);

  const actions = el("div", "hm-hook-actions");
  const refreshBtn = el("button", "hm-hook-btn", "Refresh");
  refreshBtn.type = "button";
  const readAllBtn = el("button", "hm-hook-btn", "Mark all read");
  readAllBtn.type = "button";
  const clearBtn = el("button", "hm-hook-btn hm-hook-btn-danger", "Clear");
  clearBtn.type = "button";
  actions.append(refreshBtn, readAllBtn, clearBtn);
  head.append(titleWrap, actions);

  const warn = el("div", "hm-hook-warn");
  warn.hidden = true;
  warn.append(el("span", "", "Webhook ingestion is disabled until "));
  warn.append(el("code", "", "signing_secret"));
  warn.append(el("span", "", " is set via "));
  const link = el("a", "hm-hook-link", "Settings -> Extensions");
  link.href = "#settings/extensions";
  warn.append(link, el("span", "", " (when available) or "));
  warn.append(el("code", "", "POST /api/extensions/webhook-inbox/config"));
  warn.append(el("span", "", "."));

  const note = el("p", "hm-hook-note", "Endpoint: POST /api/ext/webhook-inbox/ingest (requires Hub auth and X-Webhook-Signature-256: sha256=<hex>).");
  const empty = el("p", "hm-hook-empty", "No webhook events received yet.");
  const list = el("div", "hm-hook-list");

  root.append(head, warn, note, empty, list);
  container.replaceChildren(root);

  function syncButtons() {
    const busy = pendingMuts > 0;
    readAllBtn.disabled = busy || currentUnread === 0;
    clearBtn.disabled = busy || currentEventCount === 0;
  }

  function setUnread(n) {
    const safe = Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
    currentUnread = safe;
    unreadPill.textContent = `${safe} unread`;
    unreadPill.dataset.active = safe > 0 ? "1" : "0";
    syncButtons();
  }

  function enqueueMutation(fn) {
    const myMutId = ++latestMutId;
    mutEpoch += 1;
    pendingMuts += 1;
    syncButtons();
    const step = async () => {
      try {
        if (disposed) return;
        await fn(myMutId);
      } finally {
        pendingMuts -= 1;
        if (!disposed) syncButtons();
      }
    };
    const run = mutChain.then(step, step);
    mutChain = run.then(() => {}, () => {});
    return run;
  }

  function resetPendingBatch(notifyIfSucceeded) {
    if (notifyIfSucceeded && batchSucceeded && !disposed) api.notifyBadges();
    batchSucceeded = false;
    for (const b of pendingBtns) b.disabled = false;
    pendingBtns.clear();
  }

  async function syncAfterMutation(myMutId) {
    loadSeq += 1;
    try {
      const data = await api.fetchExt("events");
      if (disposed || myMutId !== latestMutId) return true;
      loadSeq += 1;
      batchSucceeded = false;
      pendingBtns.clear();
      empty.textContent = "No webhook events received yet.";
      render(data);
      api.notifyBadges();
      return true;
    } catch {
      if (!disposed && myMutId === latestMutId) resetPendingBatch(true);
      return false;
    }
  }

  function render(data) {
    const myRender = ++renderSeq;
    pendingBtns.clear();
    const configured = Boolean(data?.configured);
    const events = Array.isArray(data?.events) ? data.events : [];
    currentEventCount = events.length;
    warn.hidden = configured;
    setUnread(data?.unread ?? 0);
    empty.hidden = events.length > 0;
    list.replaceChildren();

    for (const ev of events) {
      const card = el("article", "hm-hook-item");
      card.dataset.read = ev.read ? "1" : "0";

      const top = el("div", "hm-hook-top");
      const tags = el("div", "hm-hook-tags");
      tags.append(el("span", "hm-hook-tag", ev.event || "webhook"));
      tags.append(el("span", "hm-hook-tag hm-hook-tag-muted", ev.source || "inbound"));
      if (!ev.read) tags.append(el("span", "hm-hook-badge", "Unread"));
      top.append(tags, el("span", "hm-hook-time", ev.received_at || ""));

      const summary = el("p", "hm-hook-summary", ev.summary || "");
      const foot = el("div", "hm-hook-foot");
      const details = el("details", "hm-hook-details");
      details.append(el("summary", "", "Payload"), el("pre", "hm-hook-pre", ev.payload_preview || ""));
      foot.append(details);

      if (!ev.read) {
        const btn = el("button", "hm-hook-mark", "Mark read");
        btn.type = "button";
        btn.addEventListener("click", () => {
          btn.disabled = true;
          pendingBtns.add(btn);
          void enqueueMutation(async (myMutId) => {
            let ok = true;
            try {
              await api.fetchExt("read", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ id: ev.id }),
              });
              batchSucceeded = true;
            } catch {
              ok = false;
            }
            if (!ok && !disposed && myRender === renderSeq) {
              pendingBtns.delete(btn);
              btn.disabled = false;
            }
            if (!disposed && myMutId === latestMutId) {
              await syncAfterMutation(myMutId);
            }
          });
        });
        foot.append(btn);
      }

      card.append(top, summary, foot);
      list.append(card);
    }
  }

  async function load(notify = false) {
    const snap = mutEpoch;
    const myLoad = ++loadSeq;
    try {
      const data = await api.fetchExt("events");
      if (disposed || pendingMuts > 0 || snap !== mutEpoch || myLoad !== loadSeq) return;
      empty.textContent = "No webhook events received yet.";
      render(data);
      if (notify) api.notifyBadges();
    } catch {
      if (!disposed && pendingMuts === 0 && snap === mutEpoch && myLoad === loadSeq) {
        empty.hidden = currentEventCount > 0;
        empty.textContent = "Could not load webhook events.";
      }
    }
  }

  refreshBtn.addEventListener("click", () => void load(true));

  readAllBtn.addEventListener("click", () => {
    void enqueueMutation(async (myMutId) => {
      try {
        await api.fetchExt("read", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ all: true }),
        });
        batchSucceeded = true;
      } catch {
        // Re-sync below to reflect authoritative server state.
      }
      if (!disposed && myMutId === latestMutId) {
        await syncAfterMutation(myMutId);
      }
    });
  });

  clearBtn.addEventListener("click", () => {
    void enqueueMutation(async (myMutId) => {
      try {
        await api.fetchExt("clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        batchSucceeded = true;
      } catch {
        // Re-sync below to reflect authoritative server state.
      }
      if (!disposed && myMutId === latestMutId) {
        await syncAfterMutation(myMutId);
      }
    });
  });

  void load(false);
  return () => {
    disposed = true;
    mutEpoch += 1;
    latestMutId += 1;
    loadSeq += 1;
    renderSeq += 1;
    container.replaceChildren();
  };
}
