function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function safeHttpUrl(raw) {
  if (typeof raw !== "string" || !raw) return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

export function mount(_slot, container, api) {
  let disposed = false;

  const root = el("section", "hm-feed");
  const head = el("header", "hm-feed-head");
  const titleWrap = el("div", "hm-feed-title");
  const unreadPill = el("span", "hm-feed-pill", "0 unread");
  titleWrap.append(el("h2", "", "Info Feed"), unreadPill);

  const actions = el("div", "hm-feed-actions");
  const refreshBtn = el("button", "hm-feed-btn hm-feed-btn-primary", "Refresh");
  refreshBtn.type = "button";
  const readAllBtn = el("button", "hm-feed-btn", "Mark all read");
  readAllBtn.type = "button";
  actions.append(refreshBtn, readAllBtn);
  head.append(titleWrap, actions);

  const hint = el("div", "hm-feed-hint");
  hint.hidden = true;
  hint.append(el("span", "", "No feeds configured. Add RSS, Atom, or JSON Feed URLs in "));
  const link = el("a", "hm-feed-link", "Settings -> Extensions");
  link.href = "#settings/extensions";
  hint.append(link, el("span", "", ", then click Refresh."));

  const errBox = el("ul", "hm-feed-errors");
  errBox.hidden = true;
  const empty = el("p", "hm-feed-empty", "Click Refresh to fetch configured feeds.");
  const list = el("div", "hm-feed-list");

  root.append(head, hint, errBox, empty, list);
  container.replaceChildren(root);

  function setUnread(count) {
    const n = Number.isFinite(count) && count > 0 ? Math.floor(count) : 0;
    unreadPill.textContent = `${n} unread`;
    unreadPill.dataset.active = n > 0 ? "1" : "0";
    readAllBtn.disabled = n === 0;
  }

  function render(data) {
    const configured = Boolean(data?.configured);
    const items = Array.isArray(data?.items) ? data.items : [];
    const errors = Array.isArray(data?.errors) ? data.errors : [];
    hint.hidden = configured;
    setUnread(data?.unread ?? 0);

    errBox.replaceChildren();
    errBox.hidden = errors.length === 0;
    for (const err of errors) {
      errBox.append(el("li", "", String(err)));
    }

    list.replaceChildren();
    empty.hidden = items.length > 0 || !configured;
    for (const item of items) {
      const card = el("article", "hm-feed-item");
      card.dataset.read = item.read ? "1" : "0";

      const top = el("div", "hm-feed-top");
      const href = safeHttpUrl(item.link);
      if (href) {
        const a = el("a", "hm-feed-item-link", item.title || href);
        a.href = href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        top.append(a);
      } else {
        top.append(el("span", "hm-feed-item-title", item.title || "Untitled"));
      }
      if (!item.read) top.append(el("span", "hm-feed-badge", "Unread"));
      card.append(top);

      if (item.summary) card.append(el("p", "hm-feed-summary", item.summary));

      const foot = el("div", "hm-feed-foot");
      const meta = el("span", "hm-feed-meta", [item.source, item.published].filter(Boolean).join(" · "));
      foot.append(meta);
      if (!item.read) {
        const btn = el("button", "hm-feed-mark", "Mark read");
        btn.type = "button";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            const res = await api.fetchExt("read", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ id: item.id }),
            });
            if (disposed) return;
            card.dataset.read = "1";
            btn.remove();
            const badge = top.querySelector(".hm-feed-badge");
            if (badge) badge.remove();
            setUnread(res?.unread ?? 0);
            api.notifyBadges();
          } catch {
            if (!disposed) btn.disabled = false;
          }
        });
        foot.append(btn);
      }
      card.append(foot);
      list.append(card);
    }
  }

  async function load() {
    try {
      const data = await api.fetchExt("items");
      if (!disposed) render(data);
    } catch {
      if (!disposed) {
        errBox.hidden = false;
        errBox.replaceChildren(el("li", "", "Could not load feed items."));
      }
    }
  }

  refreshBtn.addEventListener("click", async () => {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Refreshing...";
    try {
      const data = await api.fetchExt("refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (disposed) return;
      render(data);
      api.notifyBadges();
    } catch {
      if (!disposed) {
        errBox.hidden = false;
        errBox.replaceChildren(el("li", "", "Feed refresh failed."));
      }
    } finally {
      if (!disposed) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "Refresh";
      }
    }
  });

  readAllBtn.addEventListener("click", async () => {
    readAllBtn.disabled = true;
    try {
      await api.fetchExt("read", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ all: true }),
      });
      if (disposed) return;
      await load();
      api.notifyBadges();
    } catch {
      if (!disposed) readAllBtn.disabled = false;
    }
  });

  void load();
  return () => {
    disposed = true;
    container.replaceChildren();
  };
}
