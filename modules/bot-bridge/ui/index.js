function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function field(title, input) {
  const label = el("label", title);
  label.append(input);
  return label;
}

export function mount(_slot, container, api) {
  let disposed = false;
  const root = el("section", undefined, "hm-bridge");
  const head = el("header");
  const state = el("strong", "Checking…");
  head.append(el("h2", "Bot Bridge"), state);
  const form = el("form");
  const fields = el("fieldset");
  fields.disabled = true;
  const enabled = el("input");
  enabled.type = "checkbox";
  const toggle = el("label", undefined, "hm-bridge-toggle");
  toggle.append(enabled, el("span", "Allow signed inbound commands"));
  const provider = el("select");
  for (const name of ["Telegram", "Feishu"]) {
    const option = el("option", name);
    option.value = name.toLowerCase();
    provider.append(option);
  }
  const secret = el("input");
  secret.type = "password";
  secret.autocomplete = "new-password";
  secret.maxLength = 256;
  const senders = el("textarea");
  senders.rows = 5;
  senders.spellcheck = false;
  const save = el("button", "Save settings");
  save.type = "submit";
  const message = el("p", "Loading settings…");
  message.setAttribute("role", "status");
  fields.append(toggle, field("Provider", provider), field("Webhook secret · blank keeps current", secret),
    field("Allowed sender IDs · one per line, up to 64", senders),
    el("p", "Use Telegram user IDs or Feishu open IDs. These senders can approve or decline pending decisions."),
    save);
  form.append(fields, message);

  const audit = el("section");
  const auditHead = el("header");
  const refresh = el("button", "Refresh");
  refresh.type = "button";
  auditHead.append(el("h3", "Recent inbound activity"), refresh);
  const events = el("ol");
  audit.append(auditHead, el("p", "Last 50 callbacks this session · local time"), events);
  const columns = el("div", undefined, "hm-bridge-columns");
  columns.append(form, audit);
  root.append(head, el("code", "POST /api/ext/bot-bridge/inbound"),
    el("p", "/status · /inbox · /approve <id> · /decline <id> [reason]"), columns);
  container.replaceChildren(root);

  function showConfig(data) {
    enabled.checked = data.enabled;
    provider.value = data.provider;
    senders.value = data.allowed_sender_ids.join("\n");
    secret.value = "";
    secret.placeholder = data.has_secret ? "Secret stored" : "Not configured";
    const ready = data.enabled && data.has_secret && data.allowed_sender_ids.length > 0;
    state.textContent = ready ? "Enabled" : data.enabled ? "Blocked · missing secret or sender" : "Disabled";
    state.dataset.active = ready ? "1" : "0";
    fields.disabled = false;
  }

  async function loadAudit() {
    refresh.disabled = true;
    try {
      const data = await api.fetchExt("audit");
      if (disposed) return;
      events.replaceChildren();
      for (const entry of data.events) {
        const row = el("li");
        const status = el("b", String(entry.status));
        status.dataset.failed = entry.status >= 400 ? "1" : "0";
        row.append(el("time", new Date(entry.at).toLocaleString()),
          el("span", entry.provider + " · " + entry.command), status);
        events.append(row);
      }
      if (!data.events.length) events.append(el("li", "No callbacks recorded."));
    } catch {
      if (!disposed) events.replaceChildren(el("li", "Activity unavailable."));
    } finally {
      if (!disposed) refresh.disabled = false;
    }
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (fields.disabled) return;
    fields.disabled = true;
    message.textContent = "Saving…";
    const body = JSON.stringify({
      enabled: enabled.checked, provider: provider.value, secret: secret.value,
      allowed_sender_ids: senders.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean),
    });
    secret.value = "";
    try {
      const data = await api.fetchExt("config", {
        method: "POST", headers: { "Content-Type": "application/json" }, body,
      });
      if (!disposed) {
        showConfig(data);
        message.textContent = "Settings saved.";
      }
    } catch {
      if (!disposed) {
        message.textContent = "Save failed. Check sender IDs and re-enter any new secret.";
        fields.disabled = false;
      }
    }
  });
  refresh.addEventListener("click", loadAudit);
  api.fetchExt("config").then(data => {
    if (!disposed) {
      showConfig(data);
      message.textContent = "Changing providers? Replace both the secret and sender list.";
    }
  }).catch(() => {
    if (!disposed) {
      state.textContent = "Unavailable";
      message.textContent = "Cannot read settings. Reopen the tab to retry.";
    }
  });
  void loadAudit();
  return () => {
    disposed = true;
    secret.value = "";
    container.replaceChildren();
  };
}
