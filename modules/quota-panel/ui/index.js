function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function duration(seconds) {
  const total = Math.floor(seconds);
  const pad = n => String(n).padStart(2, "0");
  return [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60].map(pad).join(":");
}

function period(title, metrics) {
  const card = el("article");
  const values = el("dl");
  const ms = metrics?.duration_ms;
  const rate = metrics?.success_rate;
  const elapsed = !Number.isFinite(ms) ? "N/A" : ms < 1000 ? ms + " ms" : duration(ms / 1000);
  for (const [label, value] of [
    ["Turns", metrics?.turns ?? "N/A"],
    ["Elapsed", elapsed],
    ["Success", Number.isFinite(rate) ? (rate * 100).toFixed(1) + "%" : "N/A"],
  ]) {
    const metric = el("div");
    metric.append(el("dt", label), el("dd", value));
    values.append(metric);
  }
  card.append(el("h4", title), values);
  return card;
}

function group(title, data) {
  const row = el("div", undefined, "hm-quota-periods");
  row.append(el("h3", title), period("Today", data?.today), period("This week", data?.week));
  return row;
}

export function mount(_slot, container, api) {
  let disposed = false;
  const root = el("section", undefined, "hm-quota");
  const head = el("header");
  const refresh = el("button", "Refresh usage");
  head.append(el("h2", "Quota Panel"), refresh);
  const stamp = el("p", "Loading usage…");
  const metrics = el("div");
  const form = el("form");
  const fields = el("fieldset");
  fields.disabled = true;
  const rows = el("div");
  const add = el("button", "Add reset");
  add.type = "button";
  const save = el("button", "Save reminders");
  save.type = "submit";
  const actions = el("footer");
  const message = el("p", "Loading reminders…");
  message.setAttribute("role", "status");
  actions.append(add, save);
  fields.append(rows, actions);
  form.append(el("h3", "Manual resets"), el("p", "Enter local times. Reminders do not reset usage."), fields, message);
  root.append(head, el("p", "Observed HyperADE outcomes · UTC days · Weeks start Monday · Not provider balances"),
    stamp, metrics, form);
  container.replaceChildren(root);

  async function loadUsage() {
    refresh.disabled = true;
    try {
      const data = await api.fetchExt("summary");
      if (disposed) return;
      stamp.textContent = "As of " + new Date(data.as_of).toLocaleString();
      metrics.replaceChildren(group("All engines", data),
        ...data.groups.map(row => group(row.adapter_id + " · " + row.node_id, row)));
      if (!data.groups.length) metrics.append(el("p", "No confirmed turns recorded this week."));
    } catch {
      if (!disposed) {
        stamp.textContent = "Usage unavailable. Refresh to retry.";
        metrics.replaceChildren(group("All engines"));
      }
    } finally {
      if (!disposed) refresh.disabled = false;
    }
  }

  const editors = new Set();
  function tick() {
    for (const { at, clock } of editors) {
      const delta = Date.parse(at.value) - Date.now();
      clock.textContent = !Number.isFinite(delta) ? "N/A" : delta <= 0 ? "Due" : duration(Math.ceil(delta / 1000));
    }
  }

  function edit(item) {
    const row = el("div", undefined, "hm-quota-reset");
    const name = el("input");
    name.required = true;
    name.maxLength = 80;
    name.placeholder = "Engine or account";
    name.setAttribute("aria-label", "Reminder label");
    name.value = item?.label ?? "";
    const at = el("input");
    at.type = "datetime-local";
    at.step = "1";
    at.required = true;
    at.setAttribute("aria-label", "Reset time (local)");
    if (item) {
      const date = new Date(item.reset_at);
      at.value = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
    }
    const clock = el("span");
    const remove = el("button", "Remove");
    remove.type = "button";
    const editor = { name, at, clock };
    editors.add(editor);
    remove.addEventListener("click", () => {
      editors.delete(editor);
      row.remove();
      add.disabled = false;
    });
    row.append(name, at, clock, remove);
    rows.append(row);
    add.disabled = editors.size >= 32;
    tick();
  }

  refresh.addEventListener("click", loadUsage);
  add.addEventListener("click", () => edit());
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (fields.disabled) return;
    fields.disabled = true;
    message.textContent = "Saving…";
    try {
      const reset_schedules = Array.from(editors, ({ name, at }) => ({
        label: name.value.trim(), reset_at: new Date(at.value).toISOString().replace(".000Z", "Z"),
      }));
      await api.fetchExt("schedules", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reset_schedules }) });
      if (!disposed) message.textContent = "Reminders saved.";
    } catch {
      if (!disposed) message.textContent = "Not saved. Check for missing times or duplicate labels.";
    } finally {
      if (!disposed) fields.disabled = false;
    }
  });

  void loadUsage();
  api.fetchExt("schedules").then(data => {
    if (disposed) return;
    data.reset_schedules.forEach(edit);
    fields.disabled = false;
    message.textContent = "Up to 32 unique labels.";
  }).catch(() => {
    if (!disposed) message.textContent = "Reminders unavailable. Reopen the tab to retry.";
  });
  const timer = setInterval(tick, 1000);
  return () => {
    disposed = true;
    clearInterval(timer);
    editors.clear();
    container.replaceChildren();
  };
}
