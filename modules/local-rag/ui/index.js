function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function mount(_slot, container, api) {
  let disposed = false;
  let configured = false;
  let statusSeq = 0;
  let reqSeq = 0;

  const root = el("section", "hm-rag");
  const head = el("header", "hm-rag-head");
  const titleWrap = el("div", "hm-rag-title");
  titleWrap.append(el("h2", "", "Local RAG"), el("span", "hm-rag-tag", "@rag"));
  const statusPill = el("span", "hm-rag-pill", "Checking...");
  head.append(titleWrap, statusPill);

  const hint = el("div", "hm-rag-hint");
  hint.hidden = true;
  hint.append(el("span", "", "No endpoint configured yet. Set "));
  hint.append(el("code", "", "endpoint_url"));
  hint.append(el("span", "", " via "));
  const settingsLink = el("a", "hm-rag-link", "Settings -> Extensions");
  settingsLink.href = "#settings/extensions";
  hint.append(settingsLink, el("span", "", " (when available) or "));
  hint.append(el("code", "", "POST /api/extensions/local-rag/config"));
  hint.append(el("span", "", "."));

  const form = el("form", "hm-rag-form");
  const input = el("input", "hm-rag-input");
  input.type = "search";
  input.placeholder = "Search local knowledge base...";
  input.setAttribute("aria-label", "Search query");

  const limit = el("select", "hm-rag-select");
  limit.setAttribute("aria-label", "Max results");
  for (const n of [5, 8, 12, 20]) {
    const opt = el("option", "", `${n} results`);
    opt.value = String(n);
    if (n === 8) opt.selected = true;
    limit.append(opt);
  }

  const submit = el("button", "hm-rag-btn", "Search");
  submit.type = "submit";
  form.append(input, limit, submit);

  const msg = el("p", "hm-rag-msg", "Enter a query to retrieve context snippets.");
  const list = el("div", "hm-rag-list");
  root.append(head, hint, form, msg, list);
  container.replaceChildren(root);

  function setStatus(text, tone) {
    statusPill.textContent = text;
    statusPill.dataset.tone = tone || "muted";
  }

  function renderItems(items) {
    list.replaceChildren();
    if (!items.length) {
      msg.textContent = "No matching snippets returned.";
      msg.dataset.tone = "muted";
      return;
    }
    msg.textContent = `Returned ${items.length} snippet${items.length === 1 ? "" : "s"}.`;
    msg.dataset.tone = "ok";
    for (const item of items) {
      const card = el("article", "hm-rag-item");
      const meta = el("div", "hm-rag-meta");
      meta.append(el("h3", "", item.title || "Untitled"));
      if (item.source) meta.append(el("span", "hm-rag-source", item.source));
      const body = el("p", "hm-rag-snippet", item.snippet || "(empty snippet)");
      card.append(meta, body);
      list.append(card);
    }
  }

  async function loadStatus() {
    const seq = ++statusSeq;
    try {
      const data = await api.fetchExt("status");
      if (disposed || seq !== statusSeq) return;
      configured = Boolean(data && data.configured);
      hint.hidden = configured;
      setStatus(configured ? (data.endpoint_host || "Configured") : "Unconfigured", configured ? "ok" : "warn");
    } catch {
      if (!disposed && seq === statusSeq) setStatus("Unavailable", "bad");
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const query = input.value.trim();
    if (!query) {
      msg.textContent = "Enter a query first.";
      msg.dataset.tone = "warn";
      return;
    }
    const seq = ++reqSeq;
    submit.disabled = true;
    msg.textContent = "Searching...";
    msg.dataset.tone = "muted";
    try {
      const data = await api.fetchExt("context", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query, max_items: Number(limit.value) || 8 }),
      });
      if (disposed || seq !== reqSeq) return;
      renderItems(Array.isArray(data?.items) ? data.items : []);
      if (!configured) void loadStatus();
    } catch (err) {
      if (disposed || seq !== reqSeq) return;
      list.replaceChildren();
      msg.textContent = err instanceof Error && err.message
        ? `Search failed: ${err.message}`
        : "Search failed. Check endpoint_url configuration (see AGENT_SETUP.md).";
      msg.dataset.tone = "bad";
      void loadStatus();
    } finally {
      if (!disposed && seq === reqSeq) submit.disabled = false;
    }
  });

  void loadStatus();
  return () => {
    disposed = true;
    statusSeq += 1;
    reqSeq += 1;
    container.replaceChildren();
  };
}
