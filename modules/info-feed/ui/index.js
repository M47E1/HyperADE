function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function safeHttpUrl(raw) {
  if (typeof raw !== "string" || !/^https?:\/\//i.test(raw) || /[^\x21-\x7e]|\\/.test(raw)) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.username || parsed.password || parsed.hash || parsed.port === "0") return null;
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function sourceEditor() {
  const editor = el("details", "hm-feed-hint");
  const label = el("label", "hm-feed-sources", "Paste your saved list or enter one HTTP(S) URL per line (up to 16).");
  const input = el("textarea");
  input.rows = 5;
  input.spellcheck = false;
  input.placeholder = "https://example.org/rss\nhttps://example.org/news.atom";
  label.append(input);
  const copy = el("button", "hm-feed-btn", "Copy for Settings");
  copy.type = "button";
  const link = el("a", "hm-feed-link", "Settings → Extensions");
  link.href = "#settings/extensions";
  const actions = el("div", "hm-feed-actions");
  actions.append(copy, link);
  const hint = "Copy the list, paste it into Feed URLs in Settings, save there, then click Refresh.";
  const status = el("output", "", hint);
  editor.append(el("summary", "", "Edit feed URLs"), label, actions, status);

  // Only the owner's settings form saves sources. Never send draft URLs to refresh.
  const sources = () => [...new Set(input.value.split(/[\r\n,]+/).map(s => s.trim()).filter(Boolean))];
  input.addEventListener("input", event => {
    if (event.inputType === "insertFromPaste") input.value = sources().join("\n");
    status.textContent = hint;
  });
  copy.addEventListener("click", async () => {
    const urls = sources();
    if (!urls.length || urls.length > 16 || urls.some(s => s.length > 2048 || !safeHttpUrl(s))) {
      status.textContent = "Check that you have 1–16 HTTP(S) URLs without credentials or fragments.";
      return;
    }
    input.value = urls.join("\n");
    const line = urls.join(", ");
    try {
      await navigator.clipboard.writeText(line);
      status.textContent = "Copied. Paste into Feed URLs in Settings and save, then click Refresh.";
    } catch {
      input.value = line;
      input.select();
      status.textContent = "Copy the selected line manually, then paste into Feed URLs in Settings and save.";
    }
  });
  return editor;
}

// A single in-memory view, never the editor draft, DOM or pending work.
let lastView;

export function mount(_slot, container, api) {
  let snapshot = lastView?.data;
  let listTop = lastView?.listTop ?? 0;
  let layout;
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

  const editor = sourceEditor();
  editor.open = lastView?.editorOpen ?? false;
  const readError = el("p", "hm-feed-errors", "Could not save read status. Please try again.");
  readError.hidden = true;

  const errBox = el("ul", "hm-feed-errors");
  errBox.hidden = true;
  const empty = el("p", "hm-feed-empty", "Click Refresh to fetch configured feeds.");
  const list = el("div", "hm-feed-list");
  list.addEventListener("scroll", () => { if (!layout) listTop = list.scrollTop; });

  root.append(head, editor, readError, errBox, empty, list);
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
    if (!pendingMuts) readError.hidden = true;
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

  function markRead(body, btn) {
    const myRender = renderSeq;
    if (btn) {
      btn.disabled = true;
      pendingBtns.add(btn);
    }
    void enqueueMutation(async (myMutId) => {
      try {
        await api.fetchExt("read", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        batchSucceeded = true;
      } catch {
        if (!disposed && myRender === renderSeq) {
          readError.hidden = false;
          if (btn) {
            pendingBtns.delete(btn);
            btn.disabled = false;
          }
        }
      }
      if (!disposed && myMutId === latestMutId) await syncAfterMutation(myMutId);
    });
  }

  function render(data) {
    const top = layout ? listTop : list.scrollTop || 0;
    const anchor = !layout && top > 0 && Array.from(list.children).find(row => row.offsetTop + row.offsetHeight > top);
    const offset = anchor ? top - anchor.offsetTop : 0;
    renderSeq += 1;
    pendingBtns.clear();
    const configured = Boolean(data?.configured);
    const items = Array.isArray(data?.items) ? data.items : [];
    const errors = Array.isArray(data?.errors) ? data.errors : [];
    if (!configured && snapshot?.configured !== false) editor.open = true;
    snapshot = data;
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
      card.dataset.id = String(item.id);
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
        btn.addEventListener("click", () => markRead({ id: item.id }, btn));
        foot.append(btn);
      }
      card.append(foot);
      list.append(card);
    }
    const match = anchor && Array.from(list.children).find(row => row.dataset.id === anchor.dataset.id);
    list.scrollTop = match ? match.offsetTop + offset : top;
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

  readAllBtn.addEventListener("click", () => markRead({ all: true }));

  if (snapshot) {
    render(snapshot);
    list.scrollTop = listTop;
    // The host attaches the stylesheet at mount; the first layout may not scroll yet.
    if (listTop && !list.scrollTop && typeof ResizeObserver !== "undefined") {
      layout = new ResizeObserver(() => {
        if (!list.clientHeight || getComputedStyle(list).overflowY === "visible") return;
        layout.disconnect();
        layout = null;
        list.scrollTop = listTop;
      });
      layout.observe(list);
    }
  }
  void load();
  return () => {
    layout?.disconnect();
    if (!layout && list.clientHeight !== 0) listTop = list.scrollTop;
    lastView = { data: snapshot, editorOpen: editor.open, listTop };
    disposed = true;
    mutEpoch += 1;
    latestMutId += 1;
    loadSeq += 1;
    renderSeq += 1;
    container.replaceChildren();
  };
}
