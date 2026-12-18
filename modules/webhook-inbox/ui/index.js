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
  let reqSeq = 0;
  let renderSeq = 0;
  let readAllOpSeq = 0;
  let clearOpSeq = 0;
  let currentUnread = 0;
  let currentEventCount = 0;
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

  function setUnread(n) {
    const safe = Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
    currentUnread = safe;
    unreadPill.textContent = `${safe} unread`;
    unreadPill.dataset.active = safe > 0 ? "1" : "0";
    readAllBtn.disabled = safe === 0;
  }

  function render(data) {
    const myRender = ++renderSeq;
    const configured = Boolean(data?.configured);
    const events = Array.isArray(data?.events) ? data.events : [];
    currentEventCount = events.length;
    warn.hidden = configured;
    setUnread(data?.unread ?? 0);
    clearBtn.disabled = events.length === 0;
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
        btn.addEventListener("click", async () => {
          const seq = ++reqSeq;
          btn.disabled = true;
          try {
            const res = await api.fetchExt("read", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ id: ev.id }),
            });
            if (disposed || myRender !== renderSeq) return;
            card.dataset.read = "1";
            btn.remove();
            const badge = tags.querySelector(".hm-hook-badge");
            if (badge) badge.remove();
            if (seq === reqSeq) setUnread(res?.unread ?? 0);
            api.notifyBadges();
          } catch {
            if (!disposed && myRender === renderSeq) btn.disabled = false;
          }
        });
        foot.append(btn);
      }

      card.append(top, summary, foot);
      list.append(card);
    }
  }

  async function load(notify = false) {
    const seq = ++reqSeq;
    try {
      const data = await api.fetchExt("events");
      if (disposed || seq !== reqSeq) return;
      empty.textContent = "No webhook events received yet.";
      render(data);
      if (notify) api.notifyBadges();
    } catch {
      if (!disposed && seq === reqSeq) {
        empty.hidden = currentEventCount > 0;
        empty.textContent = "Could not load webhook events.";
      }
    }
  }

  refreshBtn.addEventListener("click", () => void load(true));

  readAllBtn.addEventListener("click", async () => {
    const seq = ++reqSeq;
    const opSeq = ++readAllOpSeq;
    readAllBtn.disabled = true;
    try {
      await api.fetchExt("read", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ all: true }),
      });
      if (disposed || seq !== reqSeq) return;
      await load(true);
    } catch {
      // Handled in finally using the latest unread count.
    } finally {
      if (!disposed && opSeq === readAllOpSeq) readAllBtn.disabled = currentUnread === 0;
    }
  });

  clearBtn.addEventListener("click", async () => {
    const seq = ++reqSeq;
    const opSeq = ++clearOpSeq;
    clearBtn.disabled = true;
    try {
      await api.fetchExt("clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (disposed || seq !== reqSeq) return;
      await load(true);
    } catch {
      // Handled in finally using the latest event count.
    } finally {
      if (!disposed && opSeq === clearOpSeq) clearBtn.disabled = currentEventCount === 0;
    }
  });

  void load(false);
  return () => {
    disposed = true;
    reqSeq += 1;
    renderSeq += 1;
    readAllOpSeq += 1;
    clearOpSeq += 1;
    container.replaceChildren();
  };
}
