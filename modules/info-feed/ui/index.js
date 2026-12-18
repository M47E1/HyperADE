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
  let loadSeq = 0;
  let renderSeq = 0;
  let mutEpoch = 0;
  let latestMutId = 0;
  let pendingMuts = 0;
  let pendingRefresh = 0;
  let mutChain = Promise.resolve();
  let currentUnread = 0;
  let batchSucceeded = false;
  const pendingBtns = new Set();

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
  hint.append(el("span", "", "No feeds configured. Add RSS, Atom, or JSON Feed URLs via "));
  const link = el("a", "hm-feed-link", "Settings -> Extensions");
  link.href = "#settings/extensions";
  hint.append(link, el("span", "", " (when available) or "));
  hint.append(el("code", "", "POST /api/extensions/info-feed/config"));
  hint.append(el("span", "", ", then click Refresh."));

  const errBox = el("ul", "hm-feed-errors");
  errBox.hidden = true;
  const empty = el("p", "hm-feed-empty", "Click Refresh to fetch configured feeds.");
  const list = el("div", "hm-feed-list");

  root.append(head, hint, errBox, empty, list);
  container.replaceChildren(root);

  function syncButtons() {
    const busy = pendingMuts > 0;
    refreshBtn.disabled = busy;
    refreshBtn.textContent = pendingRefresh > 0 ? "Refreshing..." : "Refresh";
    readAllBtn.disabled = busy || currentUnread === 0;
  }

  function setUnread(count) {
    const n = Number.isFinite(count) && count > 0 ? Math.floor(count) : 0;
    currentUnread = n;
    unreadPill.textContent = `${n} unread`;
    unreadPill.dataset.active = n > 0 ? "1" : "0";
    syncButtons();
  }

  function enqueueMutation(fn, isRefresh = false) {
    const myMutId = ++latestMutId;
    mutEpoch += 1;
    pendingMuts += 1;
    if (isRefresh) pendingRefresh += 1;
    syncButtons();
    const step = async () => {
      try {
        if (disposed) return;
        await fn(myMutId);
      } finally {
        pendingMuts -= 1;
        if (isRefresh) pendingRefresh -= 1;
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
      const data = await api.fetchExt("items");
      if (disposed || myMutId !== latestMutId) return true;
      loadSeq += 1;
      batchSucceeded = false;
      pendingBtns.clear();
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
        btn.addEventListener("click", () => {
          btn.disabled = true;
          pendingBtns.add(btn);
          void enqueueMutation(async (myMutId) => {
            let ok = true;
            try {
              await api.fetchExt("read", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ id: item.id }),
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
      card.append(foot);
      list.append(card);
    }
  }

  async function load(notify = false) {
    const snap = mutEpoch;
    const myLoad = ++loadSeq;
    try {
      const data = await api.fetchExt("items");
      if (disposed || pendingMuts > 0 || snap !== mutEpoch || myLoad !== loadSeq) return;
      render(data);
      if (notify) api.notifyBadges();
    } catch {
      if (!disposed && pendingMuts === 0 && snap === mutEpoch && myLoad === loadSeq) {
        errBox.hidden = false;
        errBox.replaceChildren(el("li", "", "Could not load feed items."));
      }
    }
  }

  refreshBtn.addEventListener("click", () => {
    void enqueueMutation(async (myMutId) => {
      try {
        const data = await api.fetchExt("refresh", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        if (!disposed && myMutId === latestMutId) {
          loadSeq += 1;
          batchSucceeded = false;
          pendingBtns.clear();
          render(data);
          api.notifyBadges();
        }
      } catch {
        if (!disposed && myMutId === latestMutId) {
          loadSeq += 1;
          resetPendingBatch(true);
          errBox.hidden = false;
          errBox.replaceChildren(el("li", "", "Feed refresh failed."));
        }
      }
    }, true);
  });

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

  void load();
  return () => {
    disposed = true;
    mutEpoch += 1;
    latestMutId += 1;
    loadSeq += 1;
    renderSeq += 1;
    container.replaceChildren();
  };
}
