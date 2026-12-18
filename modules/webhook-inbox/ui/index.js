function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function mountPill(container, api) {
  let disposed = false;
  const pill = el("span", "hm-hook-header-pill");
  const label = el("span", "", "Hooks");
  const count = el("b", "hm-hook-header-count", "0");
  pill.append(label, count);
  container.replaceChildren(pill);

  async function refresh() {
    try {
      const data = await api.fetchExt("badge");
      if (disposed) return;
      const n = Number(data?.unread ?? data?.count ?? 0);
      const safe = Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
      count.textContent = String(safe);
      pill.dataset.active = safe > 0 ? "1" : "0";
    } catch {
      if (!disposed) pill.dataset.active = "0";
    }
  }

  const onRefresh = () => void refresh();
  window.addEventListener("hyperade-badge-refresh", onRefresh);
  void refresh();
  return () => {
    disposed = true;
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
  warn.append(el("span", "", " is set in "));
  const link = el("a", "hm-hook-link", "Settings -> Extensions");
  link.href = "#settings/extensions";
  warn.append(link, el("span", "", "."));

  const note = el("p", "hm-hook-note", "Endpoint: POST /api/ext/webhook-inbox/ingest (requires Hub auth and X-Webhook-Signature-256: sha256=<hex>).");
  const empty = el("p", "hm-hook-empty", "No webhook events received yet.");
  const list = el("div", "hm-hook-list");

  root.append(head, warn, note, empty, list);
  container.replaceChildren(root);

  function setUnread(n) {
    const safe = Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
    unreadPill.textContent = `${safe} unread`;
    unreadPill.dataset.active = safe > 0 ? "1" : "0";
    readAllBtn.disabled = safe === 0;
  }

  function render(data) {
    const configured = Boolean(data?.configured);
    const events = Array.isArray(data?.events) ? data.events : [];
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
          btn.disabled = true;
          try {
            const res = await api.fetchExt("read", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ id: ev.id }),
            });
            if (disposed) return;
            card.dataset.read = "1";
            btn.remove();
            const badge = tags.querySelector(".hm-hook-badge");
            if (badge) badge.remove();
            setUnread(res?.unread ?? 0);
            api.notifyBadges();
          } catch {
            if (!disposed) btn.disabled = false;
          }
        });
        foot.append(btn);
      }

      card.append(top, summary, foot);
      list.append(card);
    }
  }

  async function load(notify = false) {
    try {
      const data = await api.fetchExt("events");
      if (disposed) return;
      render(data);
      if (notify) api.notifyBadges();
    } catch {
      if (!disposed) empty.textContent = "Could not load webhook events.";
    }
  }

  refreshBtn.addEventListener("click", () => void load(true));

  readAllBtn.addEventListener("click", async () => {
    readAllBtn.disabled = true;
    try {
      await api.fetchExt("read", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ all: true }),
      });
      if (!disposed) await load(true);
    } catch {
      if (!disposed) readAllBtn.disabled = false;
    }
  });

  clearBtn.addEventListener("click", async () => {
    clearBtn.disabled = true;
    try {
      await api.fetchExt("clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (!disposed) await load(true);
    } catch {
      if (!disposed) clearBtn.disabled = false;
    }
  });

  void load(false);
  return () => {
    disposed = true;
    container.replaceChildren();
  };
}
